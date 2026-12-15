"""行情引擎：价格怎么动、K 线怎么长、盘口怎么摆。

价格模型
--------
带动量延续的几何随机游走：每个 tick 的涨跌幅 = 漂移 + 15% 的上一段收益 + 随机噪声。
纯随机游走会让趋势策略永远赚不到钱（数学上就不存在趋势），
加一点动量是为了让模拟市场具备「趋势可能存在」这个基本特征。

时间加速时，单个 tick 代表的市场时间变长，波动幅度按 sqrt(时间) 缩放 ——
这是布朗运动的标准性质：4 倍时间对应 2 倍波动，而不是 4 倍。
不这么缩放，加速档位一开，价格就会瞬间飞到天上。

K 线
----
按小时分桶。虚拟时间跨过整点就开一根新 K 线；
加速档位很大时会一次跨过好几个小时，中间用前收价补齐，避免时间轴出现大洞。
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
        self._state: dict[str, dict] = {}
        self._klines: dict[str, list[dict]] = {}
        self._rng = random.Random(20261213)
        # 调试台要读的运行状态
        self.ticks = 0
        self.last_tick_at = 0.0
        self.last_error = ""
        self.paused = False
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
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        dt_seconds = self.clock.seconds_per_tick()
        scale = math.sqrt(dt_seconds / 3600.0)

        updates = []
        with self._lock:
            for symbol, state in self._state.items():
                vol = state["vol"]
                ret = (state["drift"] * (dt_seconds / 3600.0)
                       + 0.15 * state["prev_ret"]
                       + self._rng.gauss(0, vol * scale))
                ret = max(-0.12, min(0.12, ret))
                state["prev_ret"] = ret
                new_price = _round_price(max(1e-12, state["last"] * (1 + ret)))

                if state["day"] != day:
                    # 跨日：重置日内统计
                    state["day"] = day
                    state["prev_close"] = state["last"]
                    state["open"] = new_price
                    state["high"] = new_price
                    state["low"] = new_price
                    state["volume"] = 0.0

                state["last"] = new_price
                state["high"] = max(state["high"], new_price)
                state["low"] = min(state["low"], new_price)
                state["volume"] += abs(self._rng.gauss(1, 0.5)) * (2000 / max(new_price, 1e-9))
                updates.append((symbol, new_price))
                self._update_kline(symbol, now, new_price)

        with db.LOCK:
            with db.tx() as conn:
                for symbol, price in updates:
                    state = self._state[symbol]
                    conn.execute(
                        "UPDATE symbols SET last_price=?, prev_close=?, open=?, high=?,"
                        " low=?, volume=?, updated_at=? WHERE symbol=?",
                        (price, state["prev_close"], state["open"], state["high"],
                         state["low"], state["volume"], db.now_str(), symbol))

        self.ticks += 1
        self.last_tick_at = time.time()
        return True

    def fast_forward(self, count: int) -> int:
        """调试台「快进」：同步连跑 N 个 tick，不等真实时间。

        每个 tick 都走完整流程（推进价格 → 撮合挂单 → 结算检查），
        所以快进出来的成交、快照和真实跑 N 个 tick 是一回事。
        暂停状态下也会执行 —— 那是人主动按的按钮。
        """
        from .services import trading_service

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
        with self._lock:
            for state in self._state.values():
                last = state["last"]
                state["prev_close"] = last
                state["open"] = last
                state["high"] = last
                state["low"] = last
                state["volume"] = 0.0
                state["prev_ret"] = 0.0
                db.execute(
                    "UPDATE symbols SET prev_close=?, open=?, high=?, low=?,"
                    " volume=0, updated_at=? WHERE symbol=?",
                    (last, last, last, last, ts, state["symbol"]))
            return len(self._state)

    def _update_kline(self, symbol: str, now: int, price: float) -> None:
        bucket = now - now % config.TIMEFRAME_SECONDS
        bars = self._klines.setdefault(symbol, [])
        if not bars:
            bars.append({"ts": bucket, "open": price, "high": price, "low": price,
                         "close": price, "volume": 0.0})
            return

        last = bars[-1]
        if bucket > last["ts"]:
            # 补齐被跳过的整点（加速档位很大时会一次跨好几个小时）
            guard = 0
            while last["ts"] + config.TIMEFRAME_SECONDS < bucket and guard < 240:
                new_ts = last["ts"] + config.TIMEFRAME_SECONDS
                filler = {"ts": new_ts, "open": last["close"], "high": last["close"],
                          "low": last["close"], "close": last["close"], "volume": 0.0}
                bars.append(filler)
                last = filler
                guard += 1
            bars.append({"ts": bucket, "open": price, "high": price, "low": price,
                         "close": price, "volume": 0.0})
            last = bars[-1]
        last["close"] = price
        last["high"] = max(last["high"], price)
        last["low"] = min(last["low"], price)
        last["volume"] = round(last["volume"] + abs(self._rng.gauss(1, 0.4)) * 100, 4)

        if len(bars) > 3000:
            del bars[: len(bars) - 3000]

        db.execute(
            "INSERT INTO klines(symbol, ts, open, high, low, close, volume)"
            " VALUES(?,?,?,?,?,?,?) ON CONFLICT(symbol, ts) DO UPDATE SET"
            " high=excluded.high, low=excluded.low, close=excluded.close,"
            " volume=excluded.volume",
            (symbol, last["ts"], last["open"], last["high"], last["low"],
             last["close"], last["volume"]))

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
            out = []
            for state in self._state.values():
                if wanted is not None and state["symbol"] not in wanted:
                    continue
                book = self.book(state["symbol"])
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
                    "change_pct": self._change_pct(state),
                    "ts": self.clock.now(),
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
            ts = self.clock.now()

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
