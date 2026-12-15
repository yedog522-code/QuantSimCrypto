"""绩效指标统计。

回测和实盘验证共用同一套计算，保证两边口径完全一致 ——
否则会出现「回测夏普 2.1、实盘一算 0.8」这种没法解释的尴尬。

所有指标都从两条最原始的数据算出来：
    * 净值序列（每个时间点的总资产）
    * 成交明细（每笔买卖的价格、数量、手续费）

年化口径：币圈 24/7，按配置的 K 线周期折算（1h → 8760 根/年）。
"""
from __future__ import annotations

import math

from ..utils import safe_float


def _returns(totals: list[float]) -> list[float]:
    out = []
    for i in range(1, len(totals)):
        prev = totals[i - 1]
        if prev > 0:
            out.append(totals[i] / prev - 1)
    return out


def _max_drawdown(totals: list[float]) -> tuple[float, int, int]:
    """最大回撤（比例）、回撤最深时的下标、最长回撤持续根数。"""
    peak = totals[0] if totals else 0.0
    peak_idx = 0
    worst = 0.0
    worst_idx = 0
    longest = 0
    current = 0
    for i, value in enumerate(totals):
        if value >= peak:
            peak = value
            peak_idx = i
            current = 0
        else:
            current += 1
            longest = max(longest, current)
            if peak > 0:
                dd = (peak - value) / peak
                if dd > worst:
                    worst = dd
                    worst_idx = i
    return worst, worst_idx, longest


def compute_metrics(equity_curve: list[dict], trades: list[dict],
                    capital: float, periods_per_year: int = 8760,
                    benchmark_curve: list[dict] | None = None) -> dict:
    """计算全部绩效指标。

    equity_curve: [{"ts","total","cash","market_value"}]，按时间升序
    trades:       [{"side","qty","price","fee","pnl","ts"}]，卖出项带 pnl
    capital:      初始资金
    """
    capital = safe_float(capital)
    if not equity_curve:
        return _empty_metrics(capital)

    totals = [safe_float(p.get("total")) for p in equity_curve]
    final = totals[-1]
    total_return = final / capital - 1 if capital else 0.0

    # ---------------- 年化 ----------------
    bars = len(totals)
    years = bars / periods_per_year if periods_per_year else 0
    annual = ((final / capital) ** (1 / years) - 1) if years > 0 and capital > 0 and final > 0 else 0.0

    # ---------------- 回撤 ----------------
    max_dd, dd_idx, dd_len = _max_drawdown(totals)
    dd_series = []
    peak = totals[0]
    for point, value in zip(equity_curve, totals):
        peak = max(peak, value)
        dd_series.append({
            "ts": point.get("ts"),
            "drawdown": round(-(peak - value) / peak * 100, 3) if peak else 0.0,
        })

    # ---------------- 收益分布 ----------------
    rets = _returns(totals)
    mean = sum(rets) / len(rets) if rets else 0.0
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) if len(rets) > 2 else 0.0
    std = math.sqrt(var)
    downside = [r for r in rets if r < 0]
    d_var = sum(r * r for r in downside) / len(downside) if downside else 0.0
    d_std = math.sqrt(d_var)

    sharpe = (mean / std * math.sqrt(periods_per_year)) if std > 1e-12 else 0.0
    sortino = (mean / d_std * math.sqrt(periods_per_year)) if d_std > 1e-12 else 0.0
    calmar = (annual / max_dd) if max_dd > 1e-9 else 0.0
    volatility = std * math.sqrt(periods_per_year)

    # ---------------- 交易统计 ----------------
    # 平多（sell）与平空（cover）都算已平仓交易；开多/开空（buy/short）不计入胜负
    closed = [t for t in trades if t.get("side") in ("sell", "cover")]
    wins = [t for t in closed if safe_float(t.get("pnl")) > 0]
    losses = [t for t in closed if safe_float(t.get("pnl")) < 0]
    gross_win = sum(safe_float(t.get("pnl")) for t in wins)
    gross_loss = abs(sum(safe_float(t.get("pnl")) for t in losses))
    win_rate = len(wins) / len(closed) if closed else 0.0
    profit_factor = (gross_win / gross_loss) if gross_loss > 1e-9 else (float("inf") if gross_win > 0 else 0.0)
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0
    payoff = (avg_win / avg_loss) if avg_loss > 1e-9 else 0.0
    total_fee = sum(safe_float(t.get("fee")) for t in trades)

    # ---------------- 仓位暴露 ----------------
    exposure = []
    for point in equity_curve:
        total = safe_float(point.get("total"))
        mv = safe_float(point.get("market_value"))
        if total > 0:
            exposure.append(mv / total)
    avg_exposure = sum(exposure) / len(exposure) if exposure else 0.0

    # ---------------- 基准对比 ----------------
    benchmark_return = 0.0
    excess_return = 0.0
    if benchmark_curve:
        b_first = safe_float(benchmark_curve[0].get("total"))
        b_last = safe_float(benchmark_curve[-1].get("total"))
        if b_first > 0:
            benchmark_return = b_last / b_first - 1
            excess_return = total_return - benchmark_return

    return {
        "initial": round(capital, 2),
        "final": round(final, 2),
        "total_return": round(total_return * 100, 2),
        "annual_return": round(annual * 100, 2),
        "annual_reliable": years >= 0.5,
        "years": round(years, 3),
        "max_drawdown": round(max_dd * 100, 2),
        "max_drawdown_bars": dd_len,
        "max_drawdown_at": dd_idx,
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "volatility": round(volatility * 100, 2),
        "win_rate": round(win_rate * 100, 1),
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else 99.0,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "payoff": round(payoff, 2),
        "trade_count": len(trades),
        "closed_count": len(closed),
        "fee_total": round(total_fee, 2),
        "avg_exposure": round(avg_exposure * 100, 1),
        "trading_bars": bars,
        "benchmark_return": round(benchmark_return * 100, 2),
        "excess_return": round(excess_return * 100, 2),
        "drawdown_series": dd_series,
    }


def _empty_metrics(capital: float) -> dict:
    return {
        "initial": round(capital, 2), "final": round(capital, 2),
        "total_return": 0.0, "annual_return": 0.0, "annual_reliable": False,
        "years": 0.0,
        "max_drawdown": 0.0,
        "max_drawdown_bars": 0, "max_drawdown_at": 0,
        "sharpe": 0.0, "sortino": 0.0, "calmar": 0.0, "volatility": 0.0,
        "win_rate": 0.0, "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
        "payoff": 0.0, "trade_count": 0, "closed_count": 0, "fee_total": 0.0,
        "avg_exposure": 0.0, "trading_bars": 0,
        "benchmark_return": 0.0, "excess_return": 0.0,
        "drawdown_series": [],
    }
