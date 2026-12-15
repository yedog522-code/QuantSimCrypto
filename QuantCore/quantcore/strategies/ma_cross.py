"""策略一：双均线趋势跟随。

思路：短期均线上穿长期均线说明买盘转强（金叉），跟着趋势做多；
      下穿则说明趋势走坏（死叉），退出。

在币圈，这个策略的脾气被放大了：趋势来的时候很猛，震荡的时候也很磨人。
所以加了两道过滤：
    * 均线粘合（间距太小）时不发信号 —— 那是噪声，不是趋势
    * 可选「长期趋势过滤」，价格站不上长期均线就不买，避开下跌通道
"""
from __future__ import annotations

from ..core.models import Bar, Signal
from ..engine import indicators as ta
from ..utils import fmt_price
from .base import Strategy


class MaCrossStrategy(Strategy):
    key = "ma_cross"
    name = "双均线趋势"
    tagline = "快线上穿慢线买入，下穿卖出，吃趋势段"
    description = (
        "经典趋势跟随策略。用快线与慢线的交叉判断多空转换：\n"
        "· 快线上穿慢线（金叉）→ 买入，交叉时两线距离越大信号越强；\n"
        "· 快线下穿慢线（死叉）→ 卖出。\n"
        "· 可开启「趋势过滤」，只在价格站上长期均线时才买入，避开下跌通道。\n"
        "适用：单边趋势行情。震荡行情中信号会偏多，建议配合风控使用。"
    )
    params_schema = [
        {"key": "fast", "label": "快线周期", "type": "int", "default": 12,
         "min": 2, "max": 120, "step": 1, "help": "越小越灵敏，信号越多"},
        {"key": "slow", "label": "慢线周期", "type": "int", "default": 48,
         "min": 5, "max": 400, "step": 1, "help": "越大越迟钝，信号越少但更可靠"},
        {"key": "min_gap_pct", "label": "最小间距(%)", "type": "float", "default": 0.3,
         "min": 0.0, "max": 5.0, "step": 0.1, "help": "两线距离小于该值时视为粘合，不发信号"},
        {"key": "trend_ma", "label": "趋势过滤均线", "type": "int", "default": 120,
         "min": 0, "max": 500, "step": 10, "help": "填 0 表示不过滤；大于 0 时只在价格站上该均线才买入"},
        {"key": "allow_short", "label": "允许做空", "type": "bool", "default": False,
         "help": "开启后：死叉且空仓时开空，金叉时平空；关闭则只做多"},
    ]

    @property
    def warmup(self) -> int:
        slow = int(self.get("slow", 48))
        trend = int(self.get("trend_ma", 120))
        return max(slow, trend if trend > 0 else 0) + 5

    def evaluate(self, symbol: str, bars: list[Bar],
                 position: dict | None, index: int = -1) -> Signal | None:
        i = len(bars) - 1 if index < 0 else index
        if i < self.warmup:
            return None

        closes, _highs, _lows = self._ohlc(symbol, bars)
        fast_n = int(self.get("fast", 12))
        slow_n = int(self.get("slow", 48))
        if fast_n >= slow_n:
            return None  # 参数不合理，直接不出信号

        fast = self._memo(symbol, bars, f"sma{fast_n}", lambda: ta.sma(closes, fast_n))
        slow = self._memo(symbol, bars, f"sma{slow_n}", lambda: ta.sma(closes, slow_n))
        if fast[i] is None or slow[i] is None:
            return None

        gap_pct = abs(fast[i] - slow[i]) / slow[i] * 100 if slow[i] else 0.0
        min_gap = float(self.get("min_gap_pct", 0.3))
        price = bars[i].close

        # ---- 金叉：空仓开多 / 持空平空 ----
        if ta.cross_up(fast, slow, i) and gap_pct >= min_gap:
            trend_n = int(self.get("trend_ma", 120))
            if trend_n > 0 and (not position or position.get("direction") == "long"):
                trend = self._memo(symbol, bars, f"sma{trend_n}",
                                   lambda: ta.sma(closes, trend_n))
                if trend[i] is None or price < trend[i]:
                    return None  # 大趋势向下，不接飞刀
            score = 55 + min(25.0, gap_pct * 6)
            if position is None:
                return self._make(symbol, "buy", score,
                                  f"金叉：MA{fast_n}({fmt_price(fast[i])}) 上穿 "
                                  f"MA{slow_n}({fmt_price(slow[i])})，间距 {gap_pct:.2f}%",
                                  price, self.key)
            if position.get("direction") == "short":
                return self._make(symbol, "cover", 72,
                                  f"金叉平空：MA{fast_n}({fmt_price(fast[i])}) 上穿 "
                                  f"MA{slow_n}({fmt_price(slow[i])})，空头离场",
                                  price, self.key)
            return None

        # ---- 死叉：持多平多 / 空仓且允许做空则开空 ----
        if ta.cross_down(fast, slow, i):
            if position and position.get("direction") == "long":
                return self._make(symbol, "sell", 70,
                                  f"死叉：MA{fast_n}({fmt_price(fast[i])}) 下穿 "
                                  f"MA{slow_n}({fmt_price(slow[i])})，趋势转弱",
                                  price, self.key)
            if position is None and bool(self.get("allow_short", False)):
                return self._make(symbol, "short", 66,
                                  f"死叉做空：MA{fast_n}({fmt_price(fast[i])}) 下穿 "
                                  f"MA{slow_n}({fmt_price(slow[i])})，趋势转弱",
                                  price, self.key)

        return None

    def inspect(self, symbol: str, bars: list[Bar],
                position: dict | None, index: int = -1) -> dict:
        i = len(bars) - 1 if index < 0 else index
        closes, _highs, _lows = self._ohlc(symbol, bars)
        fast_n = int(self.get("fast", 12))
        slow_n = int(self.get("slow", 48))
        fast = self._memo(symbol, bars, f"sma{fast_n}", lambda: ta.sma(closes, fast_n))
        slow = self._memo(symbol, bars, f"sma{slow_n}", lambda: ta.sma(closes, slow_n))

        if i < slow_n or fast[i] is None or slow[i] is None:
            return {"state": "数据不足", "detail": f"需要至少 {self.warmup} 根 K 线", "tags": []}

        gap = (fast[i] / slow[i] - 1) * 100 if slow[i] else 0.0
        tags = [f"MA{fast_n} {fmt_price(fast[i])}", f"MA{slow_n} {fmt_price(slow[i])}"]
        if fast[i] > slow[i]:
            detail = (f"快线在慢线上方 {gap:.2f}%，持仓中，等死叉卖出" if position
                      else f"快线在慢线上方 {gap:.2f}%，多头排列，已过金叉点")
            return {"state": "多头排列", "detail": detail, "tags": tags}
        return {
            "state": "空头排列",
            "detail": f"快线在慢线下方 {abs(gap):.2f}%，等待金叉",
            "tags": tags,
        }
