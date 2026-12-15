"""市场情绪服务：涨跌家数、多空持仓比、恐慌贪婪指数。

全部由交易所的真实行情与真实持仓实时计算，不使用随机数或写死的示例值：

    · 涨跌家数：全部交易对中最新价高于 / 低于 / 等于昨收基准的家数
    · 多空持仓比：全站多头持仓名义价值 ÷ 空头持仓名义价值（按最新价估值）
    · 恐慌贪婪指数（0~100）：
          动量 30%  —— 全市场平均涨跌幅
          广度 30%  —— 上涨家数 / (上涨 + 下跌)
          波动率 20% —— 近 24 根 K 线波动率 ÷ 近 168 根基准波动率（越平静越贪婪）
          RSI 20%  —— 全市场 RSI(14) 均值
"""
from __future__ import annotations

import math

from .. import db


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _fear_greed_label(index: int) -> str:
    if index <= 24:
        return "极度恐慌"
    if index <= 44:
        return "恐慌"
    if index <= 55:
        return "中性"
    if index <= 75:
        return "贪婪"
    return "极度贪婪"


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(max(0.0, var))


def _rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder RSI。数据不足返回 None。"""
    if len(closes) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = max(diff, 0.0)
        loss = max(-diff, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 1e-12 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _long_short_ratio() -> dict:
    """全站多空持仓比：真实持仓按最新价估值。"""
    rows = db.query_all(
        "SELECT p.user_id, p.qty, p.avg_cost, s.last_price FROM positions p"
        " LEFT JOIN symbols s ON s.symbol = p.symbol WHERE p.qty != 0")
    long_value = 0.0
    short_value = 0.0
    long_positions = 0
    short_positions = 0
    long_users: set[int] = set()
    short_users: set[int] = set()
    for row in rows:
        qty = float(row["qty"] or 0.0)
        price = float(row["last_price"] or 0.0) or float(row["avg_cost"] or 0.0)
        if price <= 0:
            continue
        value = price * abs(qty)
        if qty > 0:
            long_value += value
            long_positions += 1
            long_users.add(row["user_id"])
        else:
            short_value += value
            short_positions += 1
            short_users.add(row["user_id"])
    gross = long_value + short_value
    ratio = round(long_value / short_value, 3) if short_value > 1e-9 else None
    return {
        "ratio": ratio,
        "long_value": round(long_value, 2),
        "short_value": round(short_value, 2),
        "long_pct": round(long_value / gross * 100, 1) if gross > 1e-9 else None,
        "short_pct": round(short_value / gross * 100, 1) if gross > 1e-9 else None,
        "long_positions": long_positions,
        "short_positions": short_positions,
        "long_accounts": len(long_users),
        "short_accounts": len(short_users),
    }


def compute(market) -> dict:
    """计算当前市场情绪快照（全部来自真实行情与真实持仓）。"""
    symbols = market.symbols()
    total = len(symbols)
    up = down = flat = 0
    changes: list[float] = []
    for item in symbols:
        change = float(item.get("change_pct") or 0.0)
        changes.append(change)
        if change > 0:
            up += 1
        elif change < 0:
            down += 1
        else:
            flat += 1
    active = up + down
    up_ratio = (up / active * 100.0) if active else 50.0
    avg_change = (sum(changes) / total) if total else 0.0

    rsis: list[float] = []
    vol_ratios: list[float] = []
    for item in symbols:
        symbol = item.get("symbol")
        if not symbol:
            continue
        bars = market.klines(symbol, 220)
        closes = [float(b["close"]) for b in bars if b.get("close")]
        if len(closes) < 20:
            continue
        rsi = _rsi(closes[-60:], 14)
        if rsi is not None:
            rsis.append(rsi)
        returns = [closes[i] / closes[i - 1] - 1.0
                   for i in range(1, len(closes)) if closes[i - 1] > 0]
        if len(returns) >= 48:
            recent_vol = _std(returns[-24:])
            base_vol = _std(returns[-168:] if len(returns) >= 168 else returns)
            if base_vol > 1e-9:
                vol_ratios.append(recent_vol / base_vol)

    momentum_score = _clamp(50.0 + avg_change * 5.0)
    breadth_score = _clamp(up_ratio)
    rsi_score = _clamp(sum(rsis) / len(rsis)) if rsis else 50.0
    if vol_ratios:
        vol_ratio = sum(vol_ratios) / len(vol_ratios)
        volatility_score = _clamp(50.0 + (1.0 - vol_ratio) * 50.0)
    else:
        vol_ratio = None
        volatility_score = 50.0

    index = int(round(0.30 * momentum_score + 0.30 * breadth_score
                      + 0.20 * volatility_score + 0.20 * rsi_score))
    index = max(0, min(100, index))
    return {
        "ok": True,
        "ts": int(market.clock.now()),
        "updated_at": db.now_str(),
        "symbol_count": total,
        "advance_decline": {
            "up": up,
            "down": down,
            "flat": flat,
            "total": total,
            "up_ratio": round(up_ratio, 1),
            "advance_decline_ratio": round(up / down, 2) if down else None,
            "avg_change_pct": round(avg_change, 2),
        },
        "long_short": _long_short_ratio(),
        "fear_greed": {
            "index": index,
            "label": _fear_greed_label(index),
            "components": {
                "momentum": round(momentum_score, 1),
                "breadth": round(breadth_score, 1),
                "volatility": round(volatility_score, 1),
                "rsi": round(rsi_score, 1),
            },
            "volatility_ratio": round(vol_ratio, 3) if vol_ratio is not None else None,
        },
    }
