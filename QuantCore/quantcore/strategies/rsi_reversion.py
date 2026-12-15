"""策略二：RSI 均值回归。

思路：涨得太猛会回调、跌得太狠会反弹。RSI 低于超卖线时买入，
      回到超买线时卖出。

关键补丁：只在「大趋势还没坏」时才抄底。下跌趋势里 RSI 可以长期趴在 20 以下，
      不加过滤就会一路接飞刀 —— 这是新手最容易踩的坑，在币圈尤其致命，
      因为山寨币跌起来可以腰斩再腰斩。
"""
from __future__ import annotations

from ..core.models import Bar, Signal
from ..engine import indicators as ta
from .base import Strategy


class RsiReversionStrategy(Strategy):
    key = "rsi_reversion"
    name = "RSI 均值回归"
    tagline = "超卖买入、超买卖出，赚短期情绪过度的钱"
    description = (
        "反转类策略。RSI 衡量近期涨跌力量对比，通常 0~100：\n"
        "· RSI 跌破超卖线（默认 30）后向上拐头 → 说明短期跌过头了，买入等反弹；\n"
        "· RSI 升破超买线（默认 70）→ 说明短期涨过头了，卖出兑现。\n"
        "· 内置「趋势过滤」：价格没跌破长期均线太多、或均线本身还在向上，才允许抄底。\n"
        "适用：宽幅震荡、有支撑的标的。单边暴跌行情请勿使用。"
    )
    params_schema = [
        {"key": "period", "label": "RSI 周期", "type": "int", "default": 14,
         "min": 2, "max": 60, "step": 1, "help": "常用 6 / 12 / 14 / 24"},
        {"key": "oversold", "label": "超卖线", "type": "int", "default": 30,
         "min": 5, "max": 45, "step": 1, "help": "RSI 低于该值视为跌过头"},
        {"key": "overbought", "label": "超买线", "type": "int", "default": 70,
         "min": 55, "max": 95, "step": 1, "help": "RSI 高于该值视为涨过头"},
        {"key": "trend_ma", "label": "趋势过滤均线", "type": "int", "default": 120,
         "min": 0, "max": 500, "step": 10, "help": "填 0 关闭过滤；建议保留 120 根"},
        {"key": "trend_tolerance_pct", "label": "跌破容忍度(%)", "type": "float",
         "default": 4.0, "min": 0.0, "max": 20.0, "step": 0.5,
         "help": "价格可低于长期均线多少仍算趋势未坏"},
        {"key": "allow_short", "label": "允许做空", "type": "bool", "default": False,
         "help": "开启后：RSI 进入超买区且空仓时开空，回落超卖区时平空"},
    ]

    @property
    def warmup(self) -> int:
        period = int(self.get("period", 14))
        trend = int(self.get("trend_ma", 120))
        return max(period, trend if trend > 0 else 0) + 10

    def _trend_ok(self, symbol: str, bars: list[Bar], closes: list[float], i: int) -> bool:
        """趋势是否还没坏。

        只用「价格站上均线」会把所有超卖信号都挡掉 —— 因为超卖时价格必然在均线下方。
        所以这里放宽为「价格没跌破太多」或「均线本身还在往上走」，两者满足其一即可。
        """
        trend_n = int(self.get("trend_ma", 120))
        if trend_n <= 0 or i < trend_n:
            return True

        ma = self._memo(symbol, bars, f"sma{trend_n}", lambda: ta.sma(closes, trend_n))
        if ma[i] is None:
            return False

        tol = float(self.get("trend_tolerance_pct", 4.0)) / 100.0
        not_broken = closes[i] >= ma[i] * (1 - tol)
        rising = i >= 5 and ma[i - 5] is not None and ma[i] > ma[i - 5]
        return bool(not_broken or rising)

    def evaluate(self, symbol: str, bars: list[Bar],
                 position: dict | None, index: int = -1) -> Signal | None:
        i = len(bars) - 1 if index < 0 else index
        if i < self.warmup:
            return None

        closes, _highs, _lows = self._ohlc(symbol, bars)
        period = int(self.get("period", 14))
        oversold = float(self.get("oversold", 30))
        overbought = float(self.get("overbought", 70))

        rsi = self._memo(symbol, bars, f"rsi{period}", lambda: ta.rsi(closes, period))
        if rsi[i] is None or rsi[i - 1] is None:
            return None

        cur, prev = rsi[i], rsi[i - 1]
        price = bars[i].close

        # ---- 超卖回升：空仓开多 / 持空平空 ----
        if prev <= oversold <= cur:
            depth = max(0.0, oversold - min(prev, cur))
            score = 52 + min(28.0, depth * 3 + (oversold - cur) * 1.5)
            if position is None:
                if not self._trend_ok(symbol, bars, closes, i):
                    return None  # 大趋势已经走坏，放弃这次抄底
                return self._make(symbol, "buy", score,
                                  f"RSI 从超卖区回升：{prev:.1f} → {cur:.1f}"
                                  f"（超卖线 {oversold:.0f}），短期跌过头",
                                  price, self.key)
            if position.get("direction") == "short":
                return self._make(symbol, "cover", 64,
                                  f"RSI 从超卖区回升：{prev:.1f} → {cur:.1f}，空头止盈离场",
                                  price, self.key)

        # ---- 超买：持多平多 / 空仓且允许做空则开空 ----
        if cur >= overbought and prev < overbought:
            score = 60 + min(20.0, (cur - overbought) * 2)
            if position and position.get("direction") == "long":
                return self._make(symbol, "sell", score,
                                  f"RSI 进入超买区：{prev:.1f} → {cur:.1f}"
                                  f"（超买线 {overbought:.0f}），短期涨过头",
                                  price, self.key)
            if position is None and bool(self.get("allow_short", False)):
                return self._make(symbol, "short", 58,
                                  f"RSI 进入超买区：{prev:.1f} → {cur:.1f}"
                                  f"（超买线 {overbought:.0f}），尝试做空",
                                  price, self.key)

        return None

    def inspect(self, symbol: str, bars: list[Bar],
                position: dict | None, index: int = -1) -> dict:
        i = len(bars) - 1 if index < 0 else index
        closes, _highs, _lows = self._ohlc(symbol, bars)
        period = int(self.get("period", 14))
        oversold = float(self.get("oversold", 30))
        overbought = float(self.get("overbought", 70))
        rsi = self._memo(symbol, bars, f"rsi{period}", lambda: ta.rsi(closes, period))

        if i < period or rsi[i] is None:
            return {"state": "数据不足", "detail": f"需要至少 {self.warmup} 根 K 线", "tags": []}

        cur = rsi[i]
        tags = [f"RSI{period} {cur:.1f}"]
        if cur <= oversold:
            state, detail = "超卖区", f"RSI {cur:.1f} 低于 {oversold:.0f}，等待向上拐头"
        elif cur >= overbought:
            state, detail = "超买区", f"RSI {cur:.1f} 高于 {overbought:.0f}，注意回调风险"
        elif cur < 50:
            state, detail = "偏弱", f"RSI {cur:.1f}，距离超卖线还差 {cur - oversold:.1f}"
        else:
            state, detail = "偏强", f"RSI {cur:.1f}，距离超买线还差 {overbought - cur:.1f}"
        return {"state": state, "detail": detail, "tags": tags}
