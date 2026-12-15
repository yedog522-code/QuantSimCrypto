"""技术指标计算（纯标准库，无 numpy/pandas 依赖）。

统一约定：返回与输入等长的列表，数据不足的前几项为 None，
这样策略里可以按索引直接对齐 K 线，不用担心错位。

为什么不用 numpy：这个项目要求「装了 Python 就能跑」。
几百根 K 线的指标计算，纯 Python 也就几毫秒，完全不值得为它引入依赖。
"""
from __future__ import annotations

from typing import Optional, Sequence

Num = Optional[float]


def sma(values: Sequence[float], period: int) -> list[Num]:
    """简单移动平均。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    if len(values) < period:
        return out
    window = 0.0
    for i, v in enumerate(values):
        window += float(v)
        if i >= period:
            window -= float(values[i - period])
        if i >= period - 1:
            out[i] = window / period
    return out


def ema(values: Sequence[float], period: int) -> list[Num]:
    """指数移动平均，首值用前 period 个数的均值做种子。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    seed = sum(float(v) for v in values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, len(values)):
        prev = float(values[i]) * k + prev * (1 - k)
        out[i] = prev
    return out


def rsi(values: Sequence[float], period: int = 14) -> list[Num]:
    """相对强弱指标（Wilder 平滑）。取值 0~100。"""
    period = max(2, int(period))
    n = len(values)
    out: list[Num] = [None] * n
    if n <= period:
        return out

    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        diff = float(values[i]) - float(values[i - 1])
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)

    for i in range(period + 1, n):
        diff = float(values[i]) - float(values[i - 1])
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
        period: int = 14) -> list[Num]:
    """平均真实波幅，用于设置止损距离。币圈这个指标比股票更重要：
    波动大的时候，同样 5% 的止损会被正常噪声打掉。"""
    period = max(1, int(period))
    n = len(closes)
    out: list[Num] = [None] * n
    if n < 2:
        return out

    trs: list[float] = [0.0] * n
    trs[0] = float(highs[0]) - float(lows[0])
    for i in range(1, n):
        prev_close = float(closes[i - 1])
        trs[i] = max(
            float(highs[i]) - float(lows[i]),
            abs(float(highs[i]) - prev_close),
            abs(float(lows[i]) - prev_close),
        )
    if n < period:
        return out
    first = sum(trs[1:period + 1]) / period
    out[period] = first
    prev = first
    for i in range(period + 1, n):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i] = prev
    return out


def highest(values: Sequence[float], period: int) -> list[Num]:
    """滚动最高值（含当前 bar，需要「不含当前」时由调用方自行偏移）。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if i < period - 1:
            continue
        out[i] = max(float(v) for v in values[i - period + 1:i + 1])
    return out


def lowest(values: Sequence[float], period: int) -> list[Num]:
    """滚动最低值。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if i < period - 1:
            continue
        out[i] = min(float(v) for v in values[i - period + 1:i + 1])
    return out


def stdev(values: Sequence[float], period: int) -> list[Num]:
    """滚动标准差（总体口径）。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if i < period - 1:
            continue
        window = [float(v) for v in values[i - period + 1:i + 1]]
        mean = sum(window) / period
        var = sum((v - mean) ** 2 for v in window) / period
        out[i] = var ** 0.5
    return out


def macd(values: Sequence[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> tuple[list[Num], list[Num], list[Num]]:
    """MACD：返回 (DIF, DEA, 柱状图)。

    DIF = EMA(fast) - EMA(slow)，DEA = DIF 的 EMA，柱 = (DIF - DEA) × 2。
    """
    fast_ema = ema(values, fast)
    slow_ema = ema(values, slow)
    dif: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if fast_ema[i] is not None and slow_ema[i] is not None:
            dif[i] = fast_ema[i] - slow_ema[i]

    # DEA 只对有效段做 EMA，避免前导 None 把种子算歪
    valid = [i for i, v in enumerate(dif) if v is not None]
    dea: list[Num] = [None] * len(values)
    if len(valid) >= signal:
        series = [dif[i] for i in valid]
        sub = ema(series, signal)
        for pos, idx in enumerate(valid):
            dea[idx] = sub[pos]

    hist: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if dif[i] is not None and dea[i] is not None:
            hist[i] = (dif[i] - dea[i]) * 2
    return dif, dea, hist


def bollinger(values: Sequence[float], period: int = 20,
              mult: float = 2.0) -> tuple[list[Num], list[Num], list[Num]]:
    """布林带：返回 (中轨, 上轨, 下轨)。"""
    mid = sma(values, period)
    sd = stdev(values, period)
    upper: list[Num] = [None] * len(values)
    lower: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if mid[i] is not None and sd[i] is not None:
            upper[i] = mid[i] + mult * sd[i]
            lower[i] = mid[i] - mult * sd[i]
    return mid, upper, lower


def roc(values: Sequence[float], period: int = 10) -> list[Num]:
    """变动率（百分比）。用于判断「最近 N 根涨跌了多少」。"""
    period = max(1, int(period))
    out: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if i < period:
            continue
        prev = float(values[i - period])
        if prev:
            out[i] = (float(values[i]) / prev - 1) * 100
    return out


def cross_up(fast: Sequence[Num], slow: Sequence[Num], i: int) -> bool:
    """第 i 根 K 线上，fast 是否上穿 slow。"""
    if i < 1:
        return False
    a0, b0 = fast[i - 1], slow[i - 1]
    a1, b1 = fast[i], slow[i]
    if a0 is None or b0 is None or a1 is None or b1 is None:
        return False
    return a0 <= b0 and a1 > b1


def cross_down(fast: Sequence[Num], slow: Sequence[Num], i: int) -> bool:
    """第 i 根 K 线上，fast 是否下穿 slow。"""
    if i < 1:
        return False
    a0, b0 = fast[i - 1], slow[i - 1]
    a1, b1 = fast[i], slow[i]
    if a0 is None or b0 is None or a1 is None or b1 is None:
        return False
    return a0 >= b0 and a1 < b1
