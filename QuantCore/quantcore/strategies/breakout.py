"""策略三：通道突破（唐奇安 / 海龟法简化版）。

思路：价格创出近 N 根新高，说明多头力量突破盘整，顺势跟进；
      跌破近 M 根新低则离场。

这是趋势策略里最经典的一支，逻辑简单、参数少，很适合作为「第三档」对照。
止损距离用 ATR 估算，波动越大给的空间越宽 —— 币圈的 ATR 波动非常大，
用固定百分比止损很容易被正常噪声扫掉。
"""
from __future__ import annotations

from ..core.models import Bar, Signal
from ..engine import indicators as ta
from ..utils import fmt_price
from .base import Strategy


class BreakoutStrategy(Strategy):
    key = "breakout"
    name = "通道突破"
    tagline = "创 N 根新高买入，跌破 M 根新低离场，专抓启动点"
    description = (
        "动量突破策略（唐奇安通道 / 海龟交易法的简化版）：\n"
        "· 收盘价创下最近 N 根（默认 24）最高 → 买入，意味着多方突破盘整；\n"
        "· 收盘价跌破最近 M 根（默认 12）最低 → 卖出，趋势结束。\n"
        "· 入场时用 ATR（平均真实波幅）估算合理止损距离，波动大的币种给更宽的容错。\n"
        "适用：从横盘转为趋势的启动阶段。假突破较多的行情里胜率会下降。"
    )
    params_schema = [
        {"key": "entry", "label": "突破周期 N", "type": "int", "default": 24,
         "min": 5, "max": 200, "step": 1, "help": "创 N 根新高才买入"},
        {"key": "exit", "label": "离场周期 M", "type": "int", "default": 12,
         "min": 3, "max": 100, "step": 1, "help": "跌破 M 根新低才卖出，M 应小于 N"},
        {"key": "atr_period", "label": "ATR 周期", "type": "int", "default": 14,
         "min": 5, "max": 60, "step": 1, "help": "用于估算止损距离"},
        {"key": "atr_mult", "label": "ATR 止损倍数", "type": "float", "default": 2.0,
         "min": 0.5, "max": 6.0, "step": 0.5, "help": "止损价 = 入场价 - ATR × 该倍数"},
        {"key": "min_breakout_pct", "label": "最小突破幅度(%)", "type": "float",
         "default": 0.5, "min": 0.0, "max": 5.0, "step": 0.1,
         "help": "超出前高不到该幅度视为假突破，不买"},
        {"key": "allow_short", "label": "允许做空", "type": "bool", "default": False,
         "help": "开启后：跌破 M 根新低且空仓时开空，重新突破高点时平空"},
    ]

    @property
    def warmup(self) -> int:
        return max(int(self.get("entry", 24)), int(self.get("exit", 12)),
                   int(self.get("atr_period", 14))) + 5

    def evaluate(self, symbol: str, bars: list[Bar],
                 position: dict | None, index: int = -1) -> Signal | None:
        i = len(bars) - 1 if index < 0 else index
        entry_n = int(self.get("entry", 24))
        exit_n = int(self.get("exit", 12))
        if i < self.warmup:
            return None

        price = bars[i].close

        # 注意：要比较的是「当前这根之前」的通道，不能把今天自己算进去，
        # 否则今天的收盘价永远等于今天的最高价，突破就失效了。
        window_high = max(b.high for b in bars[i - entry_n:i])
        window_low = min(b.low for b in bars[i - exit_n:i])

        # ---- 突破前 N 根最高：空仓开多 / 持空平空 ----
        min_break = float(self.get("min_breakout_pct", 0.5))
        if price > window_high:
            excess = (price / window_high - 1) * 100 if window_high else 0.0
            if position is None:
                if excess < min_break:
                    return None  # 刚蹭到前高，多半是假突破
                score = 58 + min(27.0, excess * 8)
                stop_hint = ""
                atr_n = int(self.get("atr_period", 14))
                closes, highs, lows = self._ohlc(symbol, bars)
                atr_series = self._memo(
                    symbol, bars, f"atr{atr_n}",
                    lambda: ta.atr(highs, lows, closes, atr_n))
                if atr_series[i]:
                    stop_price = price - atr_series[i] * float(self.get("atr_mult", 2.0))
                    stop_hint = f"，参考止损 {fmt_price(max(1e-8, stop_price))}"
                return self._make(symbol, "buy", score,
                                  f"突破 {entry_n} 根新高 {fmt_price(window_high)}，"
                                  f"现价 {fmt_price(price)}（超出 {excess:.2f}%）{stop_hint}",
                                  price, self.key)
            if position.get("direction") == "short":
                return self._make(symbol, "cover", 72,
                                  f"突破 {entry_n} 根新高 {fmt_price(window_high)}，"
                                  f"空头止损离场",
                                  price, self.key)

        # ---- 跌破前 M 根最低：持多平多 / 空仓且允许做空则开空 ----
        if price < window_low:
            if position and position.get("direction") == "long":
                return self._make(symbol, "sell", 72,
                                  f"跌破 {exit_n} 根新低 {fmt_price(window_low)}，"
                                  f"现价 {fmt_price(price)}，趋势结束",
                                  price, self.key)
            if position is None and bool(self.get("allow_short", False)):
                return self._make(symbol, "short", 68,
                                  f"跌破 {exit_n} 根新低 {fmt_price(window_low)}，"
                                  f"现价 {fmt_price(price)}，顺势做空",
                                  price, self.key)

        return None

    def inspect(self, symbol: str, bars: list[Bar],
                position: dict | None, index: int = -1) -> dict:
        i = len(bars) - 1 if index < 0 else index
        entry_n = int(self.get("entry", 24))
        exit_n = int(self.get("exit", 12))
        if i < self.warmup:
            return {"state": "数据不足", "detail": f"需要至少 {self.warmup} 根 K 线", "tags": []}

        price = bars[i].close
        window_high = max(b.high for b in bars[i - entry_n:i])
        window_low = min(b.low for b in bars[i - exit_n:i])
        to_high = (window_high / price - 1) * 100 if price else 0.0
        to_low = (price / window_low - 1) * 100 if window_low else 0.0

        tags = [f"{entry_n}根高 {fmt_price(window_high)}", f"{exit_n}根低 {fmt_price(window_low)}"]
        if price > window_high:
            detail = "已站上高点，持仓中" if position else "已站上高点，但未持有（错过入场）"
            return {"state": "已突破", "detail": detail, "tags": tags}
        if price < window_low:
            return {"state": "已破位", "detail": f"已跌破 {exit_n} 根低点", "tags": tags}
        return {
            "state": "区间内",
            "detail": f"距 {entry_n} 根高点还差 {to_high:.2f}%，距 {exit_n} 根低点有 {to_low:.2f}% 空间",
            "tags": tags,
        }
