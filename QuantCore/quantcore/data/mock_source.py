"""内置模拟行情源：16 个虚构的币种，24/7 连续回放。

用途：不装任何东西、不联网也能完整体验系统。
行为：用带「动量延续」的几何随机游走生成历史 K 线，并在每次轮询时推动价格小幅变化，
      模拟盘口跳动；每过 mock_bar_seconds 秒走完一根 K 线。

注意：这里的数据是**虚构的**，只用于学习和验证流程，不代表任何真实行情。
价格水平参考了 2024~2026 年的大致量级，但走势是随机生成的，不要拿去实盘对号入座。

为什么加「动量延续」
--------------------
纯随机游走（每天独立抽一个涨跌幅）在数学上很干净，但它有个致命问题：
趋势策略在纯随机序列上不可能赚钱，回测结果永远是「手续费亏光」。
真实市场存在惯性（追涨杀跌、资金流、叙事），所以这里让收益有 15% 的概率延续上一根的方向。
这不是为了让回测好看，而是为了让模拟环境至少具备「趋势可能存在」这个基本特征。
"""
from __future__ import annotations

import math
import random
import threading
import time
from datetime import datetime, timezone

from ..core.models import Bar, Quote
from ..utils import safe_float, safe_int, ts_to_day
from .base import DataSource

# (交易对, 中文名, 板块, 参考价, 单根 1h 波动率)
COIN_POOL: list[tuple[str, str, str, float, float]] = [
    ("BTC/USDT", "比特币", "主流币", 96000.0, 0.0085),
    ("ETH/USDT", "以太坊", "主流币", 3420.0, 0.0110),
    ("SOL/USDT", "Solana", "公链", 208.0, 0.0165),
    ("BNB/USDT", "币安币", "平台币", 705.0, 0.0105),
    ("XRP/USDT", "瑞波币", "支付", 2.42, 0.0150),
    ("DOGE/USDT", "狗狗币", "Meme", 0.382, 0.0210),
    ("ADA/USDT", "艾达币", "公链", 0.94, 0.0160),
    ("AVAX/USDT", "雪崩", "公链", 41.8, 0.0180),
    ("LINK/USDT", "Chainlink", "预言机", 24.6, 0.0155),
    ("DOT/USDT", "波卡", "公链", 8.45, 0.0165),
    ("LTC/USDT", "莱特币", "支付", 112.0, 0.0125),
    ("TON/USDT", "Toncoin", "公链", 6.15, 0.0175),
    ("ARB/USDT", "Arbitrum", "Layer2", 1.08, 0.0205),
    ("OP/USDT", "Optimism", "Layer2", 2.24, 0.0200),
    ("SUI/USDT", "Sui", "公链", 4.62, 0.0225),
    ("PEPE/USDT", "Pepe", "Meme", 0.0000182, 0.0300),
]

BAR_SECONDS = 3600


def _stable_seed(symbol: str) -> int:
    """把交易对转成稳定的数字，保证同一币种每次启动走势一致，便于复现。"""
    return int(math.fsum(ord(c) for c in symbol) * 7919) % 2_000_000_007


class MockSource(DataSource):
    name = "mock"
    label = "内置模拟行情（24/7 回放）"

    def __init__(self, seed: int = 20261213, bar_seconds: float = 6.0,
                 history_bars: int = 1800, timeframe_seconds: int = BAR_SECONDS,
                 spread_bps: float = 2.0):
        """bar_seconds: 每隔多少秒推进一根 K 线。

        真实行情里一根 1h 要等一小时，学习时没法验证策略。所以这里做加速回放：
        默认每 6 秒走完一根，几分钟就能看到均线交叉、突破这类事件真的发生。
        """
        self._lock = threading.RLock()
        self._rng = random.Random(seed)
        self._bars: dict[str, list[Bar]] = {}
        self._meta: dict[str, dict] = {}
        # 配置可能来自手改的 JSON，统一做类型/范围兜底
        self.bar_seconds = max(1.0, safe_float(bar_seconds, 6.0))
        self.history_bars = max(120, safe_int(history_bars, 1800))
        self.timeframe_seconds = max(60, safe_int(timeframe_seconds, BAR_SECONDS))
        self.spread_bps = max(0.0, safe_float(spread_bps, 2.0))
        self._last_tick = 0.0
        self._last_bar_at = time.time()
        self._build()

    # ------------------------------------------------------------ 构建历史
    def _build(self) -> None:
        step = self.timeframe_seconds
        now = int(time.time())
        end_ts = now - (now % step)
        total = self.history_bars

        for symbol, name, sector, ref_price, vol in COIN_POOL:
            # 每个币种用固定随机种子，保证每次启动的走势一致
            rng = random.Random(f"{symbol}-{_stable_seed(symbol)}")
            bars: list[Bar] = []
            price = ref_price * rng.uniform(0.62, 0.92)
            # 长期漂移：有的币慢慢涨，有的慢慢跌，让轮动和趋势策略有东西可做
            drift = rng.uniform(-0.00004, 0.00010)
            prev_ret = 0.0

            for k in range(total):
                ts = end_ts - (total - 1 - k) * step
                # 15% 的动量延续 + 温和漂移 + 随机噪声
                ret = drift + 0.15 * prev_ret + rng.gauss(0, vol)
                ret = max(-0.09, min(0.09, ret))
                prev_ret = ret

                open_p = price * (1 + rng.gauss(0, vol * 0.35))
                close_p = open_p * (1 + ret)
                high_p = max(open_p, close_p) * (1 + abs(rng.gauss(0, vol * 0.55)))
                low_p = min(open_p, close_p) * (1 - abs(rng.gauss(0, vol * 0.55)))
                volume = abs(rng.gauss(1, 0.45)) * (8_000_000 / max(price, 0.000001))

                bars.append(Bar(
                    ts=ts,
                    open=self._round_price(open_p),
                    high=self._round_price(high_p),
                    low=self._round_price(low_p),
                    close=self._round_price(close_p),
                    volume=round(volume, 4),
                ))
                price = close_p

            # 修正高低点关系，避免出现 high < low 这类脏数据
            for bar in bars:
                bar.high = max(bar.high, bar.open, bar.close)
                bar.low = min(bar.low, bar.open, bar.close)

            # 把整段走势按比例缩放到参考价附近。
            # 随机游走跑 1800 步之后，价格可能已经跑到参考价的 0.1 倍或 10 倍，
            # 虽然形状没问题，但「ARB 0.12 美元」这种数字一眼就假。
            # 等比缩放不改变收益率序列，策略表现完全不受影响，只是让报价看起来合理。
            last_close = bars[-1].close if bars else 0.0
            if last_close > 0:
                scale = ref_price / last_close
                for bar in bars:
                    bar.open = self._round_price(bar.open * scale)
                    bar.high = self._round_price(bar.high * scale)
                    bar.low = self._round_price(bar.low * scale)
                    bar.close = self._round_price(bar.close * scale)

            self._bars[symbol] = bars
            self._meta[symbol] = {
                "symbol": symbol,
                "name": name,
                "sector": sector,
                "base": symbol.split("/")[0],
                "quote": symbol.split("/")[-1],
                "vol": vol,
                "drift": drift,
            }

    @staticmethod
    def _round_price(price: float) -> float:
        """价格精度按量级自适应：BTC 保留 2 位，PEPE 保留 10 位。"""
        price = max(1e-12, price)
        if price >= 1000:
            return round(price, 2)
        if price >= 1:
            return round(price, 4)
        if price >= 0.01:
            return round(price, 6)
        return round(price, 10)

    # ------------------------------------------------------------ 行情推动
    def _advance(self) -> None:
        """推动行情。

        两层推进：
          1) 盘中微调：每次轮询让价格小幅抖动，模拟盘口跳动；
          2) K 线推进：每 bar_seconds 秒生成一根新 K 线。
        """
        with self._lock:
            self._advance_locked()

    def _advance_locked(self) -> None:
        now = time.time()

        if now - self._last_tick >= 0.8:
            self._last_tick = now
            for symbol, bars in self._bars.items():
                vol = self._meta[symbol]["vol"]
                last_bar = bars[-1]
                step = self._rng.gauss(0, vol / 10.0)
                new_price = last_bar.close * (1 + step)
                # 限制单次抖动幅度，别让价格在两根 K 线之间乱飞
                base = bars[-2].close if len(bars) > 1 else last_bar.open
                new_price = min(max(new_price, base * 0.94), base * 1.06)
                last_bar.close = self._round_price(new_price)
                last_bar.high = max(last_bar.high, last_bar.close)
                last_bar.low = min(last_bar.low, last_bar.close)
                last_bar.volume = round(last_bar.volume * 1.0002, 4)

        if now - self._last_bar_at >= self.bar_seconds:
            # 如果落后太多（比如电脑休眠过），一次补齐，但最多补 5 根
            steps = int((now - self._last_bar_at) // self.bar_seconds)
            self._last_bar_at = now
            for _ in range(max(1, min(5, steps))):
                self._new_bar()

    def _new_bar(self) -> None:
        """为每个币种生成新的一根 K 线。"""
        for symbol, bars in self._bars.items():
            meta = self._meta[symbol]
            vol = meta["vol"]
            last_bar = bars[-1]

            prev_ret = 0.0
            if len(bars) > 1 and bars[-2].close > 0:
                prev_ret = last_bar.close / bars[-2].close - 1

            ret = meta["drift"] + 0.15 * prev_ret + self._rng.gauss(0, vol)
            ret = max(-0.09, min(0.09, ret))

            open_p = last_bar.close * (1 + self._rng.gauss(0, vol * 0.3))
            close_p = open_p * (1 + ret)
            high_p = max(open_p, close_p) * (1 + abs(self._rng.gauss(0, vol * 0.5)))
            low_p = min(open_p, close_p) * (1 - abs(self._rng.gauss(0, vol * 0.5)))

            bars.append(Bar(
                ts=last_bar.ts + self.timeframe_seconds,
                open=self._round_price(open_p),
                high=self._round_price(high_p),
                low=self._round_price(low_p),
                close=self._round_price(close_p),
                volume=round(abs(self._rng.gauss(1, 0.45)) * (8_000_000 / max(close_p, 1e-9)), 4),
            ))
            # 控制内存：最多保留 3000 根
            if len(bars) > 3000:
                del bars[0]

    # ------------------------------------------------------------ 接口实现
    def list_symbols(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "symbol": m["symbol"],
                    "name": m["name"],
                    "base": m["base"],
                    "quote": m["quote"],
                    "sector": m["sector"],
                    "industry": m["sector"],
                }
                for m in self._meta.values()
            ]

    def get_quotes(self, symbols: list[str] | None = None) -> dict[str, Quote]:
        with self._lock:
            self._advance_locked()
            wanted = set(symbols) if symbols else None
            half = self.spread_bps / 2 / 10000.0
            out: dict[str, Quote] = {}
            for symbol, bars in self._bars.items():
                if wanted is not None and symbol not in wanted:
                    continue
                if not bars:
                    continue
                last_bar = bars[-1]
                prev = bars[-2].close if len(bars) > 1 else last_bar.open
                out[symbol] = Quote(
                    symbol=symbol,
                    name=self._meta[symbol]["name"],
                    last=last_bar.close,
                    prev_close=prev,
                    open=last_bar.open,
                    high=last_bar.high,
                    low=last_bar.low,
                    volume=last_bar.volume,
                    bid=self._round_price(last_bar.close * (1 - half)),
                    ask=self._round_price(last_bar.close * (1 + half)),
                    ts=last_bar.ts,
                )
            return out

    def get_bars(self, symbol: str, limit: int = 500) -> list[Bar]:
        with self._lock:
            self._advance_locked()
            bars = self._bars.get(symbol) or []
            limit = max(1, int(limit))
            return [
                Bar(ts=b.ts, open=b.open, high=b.high, low=b.low,
                    close=b.close, volume=b.volume)
                for b in bars[-limit:]
            ]

    def is_live(self) -> bool:
        return True

    # ------------------------------------------------------------ 模拟时钟
    def clock(self, force: bool = False) -> dict:
        """把「最新一根 K 线的时间」当作交易所时间。

        这样引擎的跨日、当日熔断、净值时间轴都跟着回放走，
        不会出现「行情已经跑了几十天、账本还停在今天」的错位。
        """
        with self._lock:
            self._advance_locked()
            last_ts = 0
            for bars in self._bars.values():
                if bars:
                    last_ts = max(last_ts, bars[-1].ts)
        if not last_ts:
            last_ts = int(time.time())

        speed = max(1.0, self.timeframe_seconds / self.bar_seconds)
        return {
            "available": True,
            "source": "mock",
            "virtual_ts": last_ts,
            "virtual_time": datetime.fromtimestamp(last_ts, tz=timezone.utc)
            .strftime("%Y-%m-%d %H:%M:%S"),
            "trading_day": ts_to_day(last_ts),
            "accelerated": speed > 1.5,
            "speed_label": f"{speed:.0f}×",
            "speed_ratio": speed,
            "step_minutes": self.timeframe_seconds / 60,
            "admin": False,
            "note": f"模拟行情每 {self.bar_seconds:g} 秒推进一根 K 线，"
                    f"相当于 {speed:.0f} 倍速（只读，不可调）",
        }

    def health(self) -> dict:
        return {
            "ok": bool(self._bars),
            "name": self.name,
            "label": self.label,
            "detail": f"{len(self._bars)} 个交易对，每 {self.bar_seconds:g} 秒一根 K 线",
        }
