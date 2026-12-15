"""行情引擎（优化版 market_optimized.py，原 market.py 不改）。

对外方法、参数和返回字段与 market.py 一致。这一版只修正确性：
跨小时补出来的 K 线会一并落盘；写数据库之前先放开行情锁，
避免和「事务里读盘口」互相卡住。

行情引擎：价格怎么动、K 线怎么长、盘口怎么摆。

价格模型
--------
带动量延续的几何随机游走：每个子步的涨跌幅 = 漂移 + 15% 的上一段收益 + 随机噪声。
纯随机游走会让趋势策略永远赚不到钱（数学上就不存在趋势），
加一点动量是为了让模拟市场具备「趋势可能存在」这个基本特征。

时间加速时，单个 tick 代表的市场时间变长，波动幅度按 sqrt(时间) 缩放 ——
这是布朗运动的标准性质：4 倍时间对应 2 倍波动，而不是 4 倍。
不这么缩放，加速档位一开，价格就会瞬间飞到天上。

但光按 sqrt 缩放还不够：如果每个 tick 只产出一个价格，那么 1800×（60 分钟/tick）
和 7200×（240 分钟/tick）下每根 1 小时 K 线只采到一个点，open=high=low=close，
画出来是一排零振幅的平线 —— 看起来就像「时间加速了但市场没波动」。
所以 tick 内部会把这段时间切成 ≤ KLINE_SUB_STEP_SECONDS（默认 5 分钟）的虚拟子步，
每个子步都推一次价格并更新 K 线 OHLC；手动步进 / 跳转 / 快进也走同一套子步模型。

K 线
----
按小时分桶。虚拟时间跨过整点就开一根新 K 线；子步模型保证每根 K 线都有多个采样点，
只有时钟被异常回拨等极端情况才会用前收价补齐空桶。
"""
from __future__ import annotations

import math
import random
import threading
import time
import zlib
from datetime import datetime, timezone

from . import config, db
from .clock import ExchangeClock


def _noise(key: str) -> float:
    return (zlib.crc32(key.encode("utf-8")) % 1000) / 1000.0


def _round_price(price: float) -> float:
    price = max(1e-12, price)
    if price >= 1000:
        return round(price, 2)
    if price >= 1:
        return round(price, 4)
    if price >= 0.01:
        return round(price, 6)
    return round(price, 10)


class MarketEngine:
    def __init__(self, clock: ExchangeClock):
        self.clock = clock
        self._lock = threading.RLock()
        # 落盘和「重置周期基准」共用。先改内存、放开行情锁，再拿数据库锁。
        # 顺序反了会和「数据库事务里读盘口」互相等待。
        self._io_lock = threading.Lock()
        self._state: dict[str, dict] = {}
        self._klines: dict[str, list[dict]] = {}
        self._rng = random.Random(20261213)
        # 调试台要读的运行状态
        self.ticks = 0
        self.last_tick_at = 0.0
        self.last_error = ""
        self.paused = False
        self._last_ts = int(self.clock.now())
        self._init_symbols()
        self._load_or_seed_klines()

    # ------------------------------------------------------------ 初始化
    def _init_symbols(self) -> None:
        for symbol, name, sector, ref_price, vol in config.SYMBOLS:
            base, _, quote = symbol.partition("/")
            row = db.query_one("SELECT * FROM symbols WHERE symbol = ?", (symbol,))
            if not row:
                db.execute(
                    "INSERT INTO symbols(symbol, name, base, quote, sector, ref_price,"
                    " volatility, drift, last_price, prev_close, open, high, low, volume,"
                    " updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (symbol, name, base, quote or "USDT", sector, ref_price, vol, 0.0,
                     ref_price, ref_price, ref_price, ref_price, ref_price, 0.0,
                     db.now_str()))
                row = db.query_one("SELECT * FROM symbols WHERE symbol = ?", (symbol,))

            self._state[symbol] = {
                "symbol": symbol,
                "name": row["name"],
                "base": row["base"],
                "quote": row["quote"],
                "sector": row["sector"],
                "ref_price": row["ref_price"],
                "vol": row["volatility"],
                "drift": row["drift"],
                "last": row["last_price"],
                "prev_close": row["prev_close"] or row["last_price"],
                "open": row["open"] or row["last_price"],
                "high": row["high"] or row["last_price"],
                "low": row["low"] or row["last_price"],
                "volume": row["volume"] or 0.0,
                "prev_ret": 0.0,
                "day": "",
            }

    def _load_or_seed_klines(self) -> None:
        for symbol in self._state:
            rows = db.query_all(
                "SELECT ts, open, high, low, close, volume FROM klines"
                " WHERE symbol = ? ORDER BY ts ASC", (symbol,))
            if rows:
                self._klines[symbol] = [dict(r) for r in rows][-3000:]
                last = self._klines[symbol][-1]
                state = self._state[symbol]
                state["last"] = last["close"]
                state["prev_close"] = last["open"] or last["close"]
                state["open"] = last["open"]
                state["high"] = max(state["high"], last["high"])
                state["low"] = min(state["low"], last["low"])
                continue
            self._seed_symbol(symbol)

    def _seed_symbol(self, symbol: str) -> None:
        """生成历史 K 线：从参考价反推，再等比缩放回参考价。"""
        state = self._state[symbol]
        vol = state["vol"]
        ref = state["ref_price"]
        rng = random.Random(f"{symbol}-seed")
        now = self.clock.now()
        end_bucket = now - now % config.TIMEFRAME_SECONDS
        total = config.SEED_KLINES

        bars: list[dict] = []
        price = ref * rng.uniform(0.62, 0.92)
        drift = rng.uniform(-0.00004, 0.00010)
        prev_ret = 0.0
        for k in range(total):
            ts = end_bucket - (total - 1 - k) * config.TIMEFRAME_SECONDS
            ret = drift + 0.15 * prev_ret + rng.gauss(0, vol)
            ret = max(-0.09, min(0.09, ret))
            prev_ret = ret
            open_p = price * (1 + rng.gauss(0, vol * 0.35))
            close_p = open_p * (1 + ret)
            high_p = max(open_p, close_p) * (1 + abs(rng.gauss(0, vol * 0.55)))
            low_p = min(open_p, close_p) * (1 - abs(rng.gauss(0, vol * 0.55)))
            bars.append({
                "ts": ts,
                "open": _round_price(open_p),
                "high": _round_price(high_p),
                "low": _round_price(low_p),
                "close": _round_price(close_p),
                "volume": round(abs(rng.gauss(1, 0.45)) * (8_000_000 / max(close_p, 1e-9)), 4),
            })
            price = close_p

        for bar in bars:
            bar["high"] = max(bar["high"], bar["open"], bar["close"])
            bar["low"] = min(bar["low"], bar["open"], bar["close"])

        # 缩放到参考价附近，避免「ARB 0.12 美元」这种一眼假的数字
        last_close = bars[-1]["close"] if bars else 0
        if last_close > 0:
            scale = ref / last_close
            for bar in bars:
                bar["open"] = _round_price(bar["open"] * scale)
                bar["high"] = _round_price(bar["high"] * scale)
                bar["low"] = _round_price(bar["low"] * scale)
                bar["close"] = _round_price(bar["close"] * scale)

        with db.LOCK:
            with db.tx() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO klines(symbol, ts, open, high, low, close, volume)"
                    " VALUES(?,?,?,?,?,?,?)",
                    [(symbol, b["ts"], b["open"], b["high"], b["low"],
                      b["close"], b["volume"]) for b in bars])

        self._klines[symbol] = bars
        state["last"] = bars[-1]["close"]
        state["prev_close"] = bars[-1]["open"] or bars[-1]["close"]
        state["open"] = bars[-1]["open"]
        state["high"] = bars[-1]["high"]
        state["low"] = bars[-1]["low"]
        state["volume"] = bars[-1]["volume"]
        db.execute("UPDATE symbols SET last_price=?, prev_close=?, open=?, high=?, low=?,"
                   " volume=?, updated_at=? WHERE symbol=?",
                   (state["last"], state["prev_close"], state["open"], state["high"],
                    state["low"], state["volume"], db.now_str(), symbol))

    # ------------------------------------------------------------ 推进
    def tick(self, force: bool = False) -> bool:
        """推进一格行情。返回 False 表示被暂停拦住了、什么都没做。

        force=True 用于调试台的「单步 / 快进」：那是人主动按的，
        即使行情暂停也要真的走一格。
        """
        if self.paused and not force:
            return False

        self.clock.advance_tick()
        now = self.clock.now()
        base_dt = max(config.TICK_INTERVAL, self.clock.seconds_per_tick())
        if self._last_ts <= 0 or now <= self._last_ts:
            elapsed = base_dt
        else:
            # 用虚拟时间差作为实际经过时间：既包含档位推进，也包含真实等待与手动跳转
            elapsed = max(base_dt, float(now - self._last_ts))
        start_ts = now - elapsed
        updates, dirty = self._step_span(start_ts, now)
        self._flush(updates, dirty)
        self._last_ts = now

        self.ticks += 1
        self.last_tick_at = time.time()
        return True

    def _step_span(self, start_ts: float, end_ts: float) -> tuple[list[tuple[str, float]], dict]:
        """模拟 [start_ts, end_ts] 这一段虚拟时间的行情路径（tick 与手动跳转共用）。

        把跨度切成不超过 KLINE_SUB_STEP_SECONDS 的虚拟子步，每个子步：
            · 按 sqrt(子步秒数/3600) 缩放波动率推一次价格
            · 更新日内 high/low/volume 与持仓估值用的最新价
            · 把该价格写入对应小时 K 线的 open/high/low/close
        返回 (最终价格列表, 需要落盘的 K 线字典 {(symbol, ts): bar})。
        """
        span = max(0.0, float(end_ts) - float(start_ts))
        if span <= 0:
            return [], {}
        sub = max(1.0, float(config.KLINE_SUB_STEP_SECONDS))
        steps = max(1, int(math.ceil(span / sub)))
        dt = span / steps
        dt_hours = dt / 3600.0
        scale = math.sqrt(dt_hours)
        vol_scale = max(0.05, dt / max(config.TICK_INTERVAL, 1.0))
        dirty: dict[tuple[str, int], dict] = {}

        with self._lock:
            for k in range(1, steps + 1):
                ts = int(round(start_ts + k * dt))
                day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                for symbol, state in self._state.items():
                    vol = state["vol"]
                    prev_price = state["last"]
                    ret = (state["drift"] * dt_hours
                           + 0.15 * state["prev_ret"]
                           + self._rng.gauss(0, vol * scale))
                    ret = max(-0.12, min(0.12, ret))
                    state["prev_ret"] = ret
                    new_price = _round_price(max(1e-12, prev_price * (1 + ret)))
                    # 子步内部也给出上下影线（与历史 K 线种子同一套模型），
                    # 这样 5 分钟采样合成的 1 小时 K 线也有合理的最高/最低价。
                    wick = vol * scale * 0.55
                    if wick > 0:
                        bar_high = _round_price(max(prev_price, new_price)
                                                * (1 + abs(self._rng.gauss(0, wick))))
                        bar_low = _round_price(max(1e-12, min(prev_price, new_price)
                                                   * (1 - abs(self._rng.gauss(0, wick)))))
                    else:
                        bar_high = max(prev_price, new_price)
                        bar_low = min(prev_price, new_price)

                    if state["day"] != day:
                        # 跨日：重置日内统计
                        state["day"] = day
                        state["prev_close"] = prev_price
                        state["open"] = new_price
                        state["high"] = max(new_price, bar_high)
                        state["low"] = min(new_price, bar_low)
                        state["volume"] = 0.0

                    state["last"] = new_price
                    state["high"] = max(state["high"], new_price, bar_high)
                    state["low"] = min(state["low"], new_price, bar_low)
                    state["volume"] += (abs(self._rng.gauss(1, 0.5))
                                        * (2000 / max(new_price, 1e-9)) * vol_scale)
                    for bar in self._update_kline(symbol, ts, new_price, vol_scale,
                                                  bar_high, bar_low):
                        dirty[(symbol, bar["ts"])] = bar

            updates = [(symbol, state["last"]) for symbol, state in self._state.items()]
        return updates, dirty

    def _flush(self, updates: list[tuple[str, float]], dirty: dict) -> None:
        """把本轮价格与 K 线一次性落盘（一个事务、一次 executemany）。

        先在行情锁里抄一份快照，放开锁再写库。不能边握着行情锁边写库。
        """
        if not updates and not dirty:
            return
        symbols = [symbol for symbol, _price in updates]
        with self._io_lock:
            with self._lock:
                rows = []
                for symbol in symbols:
                    state = self._state.get(symbol)
                    if not state:
                        continue
                    rows.append((state["last"], state["prev_close"], state["open"],
                                 state["high"], state["low"], state["volume"], symbol))
                dirty_rows = [
                    (sym, bar["ts"], bar["open"], bar["high"], bar["low"],
                     bar["close"], bar["volume"])
                    for (sym, _ts), bar in dirty.items()]
            ts = db.now_str()
            with db.tx() as conn:
                if rows:
                    conn.executemany(
                        "UPDATE symbols SET last_price=?, prev_close=?, open=?, high=?,"
                        " low=?, volume=?, updated_at=? WHERE symbol=?",
                        [(price, prev, open_, high, low, volume, ts, symbol)
                         for price, prev, open_, high, low, volume, symbol in rows])
                if dirty_rows:
                    conn.executemany(
                        "INSERT INTO klines(symbol, ts, open, high, low, close, volume)"
                        " VALUES(?,?,?,?,?,?,?) ON CONFLICT(symbol, ts) DO UPDATE SET"
                        " open=excluded.open, high=excluded.high, low=excluded.low,"
                        " close=excluded.close, volume=excluded.volume",
                        dirty_rows)

    def simulate_elapsed(self, now: int | None = None) -> int:
        """手动步进 / 跳转 / 快进之后，把行情沿虚拟时间补齐到 now。

        以前 step()/jump()/快进只改时钟，价格一动不动，K 线被补成一片平线；
        现在走和 tick 完全相同的子步模型，每个子步都推价格并更新 K 线 OHLC。
        行情暂停时保持价格冻结，只把基准时间对齐。返回模拟的子步数。
        """
        if now is None:
            now = int(self.clock.now())
        now = int(now)
        with self._lock:
            start = self._last_ts
        if start <= 0 or now <= start:
            with self._lock:
                self._last_ts = now
            return 0
        if self.paused:
            with self._lock:
                self._last_ts = now
            return 0
        # 单次最多模拟 MAX_ADVANCE_MINUTES（30 天），避免异常跨度卡住线程
        max_span = float(config.MAX_ADVANCE_MINUTES) * 60.0
        if now - start > max_span:
            start = now - max_span
        steps = max(1, int(math.ceil((now - start) / max(1.0, float(config.KLINE_SUB_STEP_SECONDS)))))
        updates, dirty = self._step_span(start, now)
        self._flush(updates, dirty)
        with self._lock:
            self._last_ts = now
        return steps

    def reset_clock_baseline(self) -> None:
        """「回到实时」后把行情时间基准对齐到当前虚拟时间，避免下次 tick 误判跨度。"""
        with self._lock:
            self._last_ts = int(self.clock.now())

    def fast_forward(self, count: int) -> int:
        """调试台「快进」：同步连跑 N 个 tick，不等真实时间。

        每个 tick 都走完整流程（推进价格 → 撮合挂单 → 结算检查），
        所以快进出来的成交、快照和真实跑 N 个 tick 是一回事。
        暂停状态下也会执行 —— 那是人主动按的按钮。
        """
        # 快进走优化版交易服务，结算失败才会把原因打出来。
        from .services import trading_service_optimized as trading_service

        done = 0
        for _ in range(max(0, int(count))):
            if not self.tick(force=True):
                break
            try:
                trading_service.accrue_interest()
                trading_service.tick_orders(self)
                trading_service.check_liquidations(self)
                trading_service.auto_settle()
            except Exception as exc:       # 快进中途出错要留痕，但不能把请求打断
                self.last_error = f"{type(exc).__name__}: {exc}"
            done += 1
        return done

    def set_paused(self, paused: bool) -> dict:
        """暂停 / 恢复：行情推进与虚拟时间一起停，账本时间戳也一起停。"""
        self.paused = bool(paused)
        self.clock.set_paused(self.paused)
        return self.status()

    def status(self) -> dict:
        return {
            "running": not self.paused,
            "paused": self.paused,
            "ticks": self.ticks,
            "last_tick_at": self.last_tick_at,
            "interval": config.TICK_INTERVAL,
            "last_error": self.last_error,
        }

    def reset_period_baseline(self) -> int:
        """结算时重置「周期基准」：让 24h 涨跌幅从这一刻重新起算。

        只改基准（prev_close / open / high / low / 成交量），不改最新价 ——
        结算不是行情事件，价格不该跳。
        """
        ts = db.now_str()
        with self._io_lock:
            with self._lock:
                rows = []
                for state in self._state.values():
                    last = state["last"]
                    state["prev_close"] = last
                    state["open"] = last
                    state["high"] = last
                    state["low"] = last
                    state["volume"] = 0.0
                    state["prev_ret"] = 0.0
                    rows.append((last, last, last, last, ts, state["symbol"]))
            if rows:
                with db.tx() as conn:
                    conn.executemany(
                        "UPDATE symbols SET prev_close=?, open=?, high=?, low=?,"
                        " volume=0, updated_at=? WHERE symbol=?",
                        rows)
            return len(rows)

    def _update_kline(self, symbol: str, now: int, price: float,
                      vol_scale: float = 1.0,
                      high: float | None = None, low: float | None = None) -> list[dict]:
        """把一次采样价格写进对应小时 K 线（只在内存里改，落盘由调用方批量 flush）。

        返回本轮新建或改过的桶。跨小时补出来的空桶也算，否则它们只活在内存里。
        """
        bucket = now - now % config.TIMEFRAME_SECONDS
        bars = self._klines.setdefault(symbol, [])
        hi = max(price, high) if high is not None else price
        lo = min(price, low) if low is not None else price
        # 补出来的空桶也要返回，调用方才能把它们写进数据库。
        # 以前只返回当前桶，重启后这些小时就没了。
        touched: list[dict] = []
        if not bars:
            bar = {"ts": bucket, "open": price, "high": hi, "low": lo,
                   "close": price, "volume": 0.0}
            bars.append(bar)
            last = bar
        else:
            last = bars[-1]
            if bucket > last["ts"]:
                # 正常情况下子步 ≤ 5 分钟，会逐小时采样，不会跳过整根 K 线；
                # 这里保留补桶逻辑只作为异常跨度（如一次跳过数小时）的兜底。
                guard = 0
                while last["ts"] + config.TIMEFRAME_SECONDS < bucket and guard < 240:
                    new_ts = last["ts"] + config.TIMEFRAME_SECONDS
                    filler = {"ts": new_ts, "open": last["close"], "high": last["close"],
                              "low": last["close"], "close": last["close"], "volume": 0.0}
                    bars.append(filler)
                    touched.append(filler)
                    last = filler
                    guard += 1
                bar = {"ts": bucket, "open": price, "high": hi, "low": lo,
                       "close": price, "volume": 0.0}
                bars.append(bar)
                last = bar
            else:
                # 同一根 K 线（或时钟回拨）：更新收盘价与最高/最低价
                last["close"] = price
                last["high"] = max(last["high"], price, hi)
                last["low"] = min(last["low"], price, lo)

        last["volume"] = round(
            last["volume"] + abs(self._rng.gauss(1, 0.4)) * 100 * max(0.05, vol_scale), 4)
        touched.append(last)

        if len(bars) > 3000:
            del bars[: len(bars) - 3000]
        return touched

    # ------------------------------------------------------------ 查询
    def symbols(self) -> list[dict]:
        with self._lock:
            out = []
            for state in self._state.values():
                out.append({
                    "symbol": state["symbol"],
                    "name": state["name"],
                    "base": state["base"],
                    "quote": state["quote"],
                    "sector": state["sector"],
                    "last": state["last"],
                    "change_pct": self._change_pct(state),
                })
            out.sort(key=lambda x: x["symbol"])
            return out

    @staticmethod
    def _change_pct(state: dict) -> float:
        prev = state["prev_close"] or state["last"]
        return round((state["last"] / prev - 1) * 100, 2) if prev else 0.0

    def quotes(self, symbols: list[str] | None = None) -> list[dict]:
        wanted = set(symbols) if symbols else None
        with self._lock:
            snapped = []
            for state in self._state.values():
                if wanted is not None and state["symbol"] not in wanted:
                    continue
                snapped.append({
                    "symbol": state["symbol"],
                    "name": state["name"],
                    "last": state["last"],
                    "prev_close": state["prev_close"],
                    "open": state["open"],
                    "high": state["high"],
                    "low": state["low"],
                    "volume": state["volume"],
                    "change_pct": self._change_pct(state),
                })
        # 盘口用刚抄下来的最新价来合成，这样报价内部是一致的，
        # 也不用握着行情锁去读时钟（时钟首次加载会访问数据库）。
        out = []
        for state in snapped:
            ts = self.clock.now()
            book = self._book_from(state["symbol"], state["last"], ts)
            out.append({
                "symbol": state["symbol"],
                "name": state["name"],
                "last": state["last"],
                "prev_close": state["prev_close"],
                "open": state["open"],
                "high": state["high"],
                "low": state["low"],
                "volume": round(state["volume"], 4),
                "bid": book["bids"][0]["price"] if book["bids"] else state["last"],
                "ask": book["asks"][0]["price"] if book["asks"] else state["last"],
                "change_pct": state["change_pct"],
                "ts": ts,
                "status": "trading",
            })
        out.sort(key=lambda x: x["symbol"])
        return out

    def klines(self, symbol: str, limit: int = 500) -> list[dict]:
        with self._lock:
            bars = self._klines.get(symbol) or []
            return [dict(b) for b in bars[-max(1, int(limit)):]]

    def last_price(self, symbol: str) -> float:
        with self._lock:
            state = self._state.get(symbol)
            return state["last"] if state else 0.0

    # ------------------------------------------------------------ 盘口
    def book(self, symbol: str, levels: int = config.DEPTH_LEVELS) -> dict:
        """合成订单簿。

        模拟盘没有真实对手方，盘口由「最新价 + 价差 + 深度」合成。
        它决定了市价单会吃到什么价、大单会不会打穿 —— 这就是滑点的来源。
        """
        with self._lock:
            state = self._state.get(symbol)
            if not state:
                return {"symbol": symbol, "ts": 0, "last": 0, "bids": [], "asks": []}
            last = state["last"]
        # 时钟放在行情锁外面读：首次 now() 会访问数据库。
        ts = self.clock.now()
        return self._book_from(symbol, last, ts, levels)

    def _book_from(self, symbol: str, last: float, ts: int,
                   levels: int = config.DEPTH_LEVELS) -> dict:
        """用给定的最新价和时间合成盘口。买卖价公式与原来的 book() 相同。"""
        half = config.SPREAD_BPS / 2 / 10000.0
        step = max(0.5, config.SPREAD_BPS) / 10000.0
        seed = f"{symbol}|{ts // 60}"

        bids, asks = [], []
        for i in range(levels):
            bid_px = _round_price(last * (1 - half - step * i))
            ask_px = _round_price(last * (1 + half + step * i))
            bid_notional = config.DEPTH_NOTIONAL * (0.55 + 0.9 * _noise(f"{seed}|b{i}"))
            ask_notional = config.DEPTH_NOTIONAL * (0.55 + 0.9 * _noise(f"{seed}|a{i}"))
            bids.append({"price": bid_px, "qty": round(bid_notional / max(bid_px, 1e-12), 6)})
            asks.append({"price": ask_px, "qty": round(ask_notional / max(ask_px, 1e-12), 6)})

        mid = (bids[0]["price"] + asks[0]["price"]) / 2 if bids and asks else last
        return {
            "symbol": symbol,
            "ts": ts,
            "last": last,
            "best_bid": bids[0]["price"] if bids else last,
            "best_ask": asks[0]["price"] if asks else last,
            "spread_bps": round((asks[0]["price"] - bids[0]["price"]) / mid * 10000, 2)
            if mid else 0.0,
            "bids": bids,
            "asks": asks,
        }

    def overview(self) -> dict:
        quotes = self.quotes()
        if not quotes:
            return {"count": 0, "up": 0, "down": 0, "turnover": 0.0}
        up = sum(1 for q in quotes if q["change_pct"] > 0)
        down = sum(1 for q in quotes if q["change_pct"] < 0)
        with self._lock:
            turnover = sum(q["last"] * q["volume"] for q in quotes)
        return {
            "count": len(quotes),
            "up": up,
            "down": down,
            "flat": len(quotes) - up - down,
            "turnover": round(turnover, 2),
        }
