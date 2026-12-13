"""交易成本计算。回测与实盘共用，保证两边口径一致。

币圈成本比 A 股简单，但坑不一样：
    * 没有印花税、过户费，只有手续费
    * 手续费分 taker（吃单）/ maker（挂单），差一倍很常见
    * 滑点在币圈比股票更明显，尤其是小币种，回测忽略它会严重高估收益
"""
from __future__ import annotations

from ..utils import safe_float


def calc_fee(amount: float, side: str = "buy", fee_conf: dict | None = None,
             liquidity: str = "taker") -> float:
    """计算单笔成交的手续费。

    amount:    成交金额（价格 × 数量）
    side:      'buy' / 'sell'（当前费率不分方向，保留参数是为了兼容按方向计费的交易所）
    liquidity: 'taker' 主动吃单 / 'maker' 挂单被动成交
    """
    conf = fee_conf or {}
    amount = max(0.0, safe_float(amount))
    if amount <= 0:
        return 0.0
    rate = safe_float(conf.get("maker_rate"), 0.0004) if liquidity == "maker" \
        else safe_float(conf.get("taker_rate"), 0.0008)
    return round(amount * max(0.0, rate), 8)


def apply_slippage(price: float, side: str, fee_conf: dict | None = None) -> float:
    """按配置的滑点把成交价往不利方向推一点。

    真实交易里永远不可能刚好按你看到的价成交，回测忽略滑点会严重高估收益。
    """
    conf = fee_conf or {}
    bps = max(0.0, safe_float(conf.get("slippage_bps"), 4))
    price = safe_float(price)
    if price <= 0:
        return 0.0
    factor = 1 + bps / 10000.0 if side == "buy" else 1 - bps / 10000.0
    return round(max(1e-8, price * factor), 8)
