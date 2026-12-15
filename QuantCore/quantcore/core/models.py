"""核心数据模型。

全部用 dataclass 定义，并统一提供 to_dict()，方便直接转成 JSON 给前端。
所有对外交互的字段名都是固定的，改字段名等于破坏接口契约，请谨慎。

与股票版最大的差别：qty 是 float，不是 int。
0.0035 BTC 是合法仓位，强行用整数会把小额策略直接卡死。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..utils import now_ts, safe_float


def _q(value: float) -> float:
    """币量统一保留 8 位小数，去掉浮点尾巴（0.30000000000000004 → 0.3）。"""
    return round(safe_float(value), 8)


@dataclass
class Bar:
    """一根 K 线（默认 1 小时）。"""
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ts": int(self.ts),
            "open": round(self.open, 6),
            "high": round(self.high, 6),
            "low": round(self.low, 6),
            "close": round(self.close, 6),
            "volume": round(self.volume, 4),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Bar":
        return cls(
            ts=int(safe_float(raw.get("ts"))),
            open=safe_float(raw.get("open")),
            high=safe_float(raw.get("high")),
            low=safe_float(raw.get("low")),
            close=safe_float(raw.get("close")),
            volume=safe_float(raw.get("volume")),
        )


@dataclass
class Quote:
    """实时（或最新）报价快照。

    bid / ask 是模拟盘口的最优买卖价。回测用不到，但模拟撮合必须用：
    买入按 ask 成交、卖出按 bid 成交，这个价差就是真实的交易摩擦。
    """
    symbol: str
    name: str = ""
    last: float = 0.0
    prev_close: float = 0.0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    volume: float = 0.0
    bid: float = 0.0
    ask: float = 0.0
    ts: int = field(default_factory=now_ts)
    status: str = "trading"

    @property
    def change_pct(self) -> float:
        if not self.prev_close:
            return 0.0
        return (self.last - self.prev_close) / self.prev_close

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "last": round(self.last, 6),
            "prev_close": round(self.prev_close, 6),
            "open": round(self.open, 6),
            "high": round(self.high, 6),
            "low": round(self.low, 6),
            "bid": round(self.bid or self.last, 6),
            "ask": round(self.ask or self.last, 6),
            "volume": round(self.volume, 4),
            "change_pct": round(self.change_pct * 100, 2),
            "ts": int(self.ts),
            "status": self.status,
        }


@dataclass
class Signal:
    """策略产生的交易信号。

    action: 'buy' 开多 / 'sell' 平多 / 'short' 开空 / 'cover' 平空
    score:  0~100 的信号强度，用于全自动模式下的排序选币
    reason: 给用户看的中文说明，前端会原样展示
    """
    symbol: str
    action: str
    score: float = 50.0
    reason: str = ""
    strategy: str = ""
    price: float = 0.0
    ts: int = field(default_factory=now_ts)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "action": self.action,
            "score": round(self.score, 1),
            "reason": self.reason,
            "strategy": self.strategy,
            "price": round(self.price, 6),
            "ts": int(self.ts),
        }


@dataclass
class Position:
    """一笔持仓。avg_cost 为摊薄后的持仓成本（含买入手续费）。

    qty 带符号：正数 = 多头（做多），负数 = 空头（做空）。
    空头的 avg_cost 是开空均价（卖出价），盈亏 = (avg_cost - last) * |qty|。

    peak 记录持仓期间最有利的价格：多头是最高价，空头是最低价（谷值），
    用于移动止损（trailing stop）。
    币圈趋势一旦起来很猛，回撤也猛，固定止损经常「刚被扫掉就反弹」，
    移动止损是更贴合这个市场的保护方式。
    """
    symbol: str
    name: str = ""
    qty: float = 0.0
    avg_cost: float = 0.0
    last: float = 0.0
    peak: float = 0.0
    opened_at: int = field(default_factory=now_ts)

    @property
    def direction(self) -> str:
        return "short" if self.qty < 0 else "long"

    @property
    def abs_qty(self) -> float:
        return abs(self.qty)

    @property
    def market_value(self) -> float:
        # 空头为负数（负债市值），多空相加即账户净持仓市值
        return self.last * self.qty

    @property
    def cost_value(self) -> float:
        return self.avg_cost * abs(self.qty)

    @property
    def pnl(self) -> float:
        # 多空通用：(现价 - 成本) × 带符号数量
        return (self.last - self.avg_cost) * self.qty

    @property
    def pnl_pct(self) -> float:
        if not self.cost_value:
            return 0.0
        return self.pnl / self.cost_value

    def to_view(self) -> dict:
        """策略 evaluate() 用的持仓摘要（纯字典，策略不直接碰 Position 对象）。"""
        return {
            "qty": self.qty,
            "abs_qty": abs(self.qty),
            "direction": self.direction,
            "avg_cost": self.avg_cost,
            "pnl_pct": self.pnl_pct,
        }

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "direction": self.direction,
            "qty": _q(self.qty),
            "abs_qty": _q(abs(self.qty)),
            "avg_cost": round(self.avg_cost, 6),
            "last": round(self.last, 6),
            "peak": round(self.peak, 6),
            "market_value": round(self.market_value, 2),
            "cost_value": round(self.cost_value, 2),
            "pnl": round(self.pnl, 2),
            "pnl_pct": round(self.pnl_pct * 100, 2),
            "opened_at": int(self.opened_at),
        }


@dataclass
class Fill:
    """一笔成交。一张委托可能对应多笔成交（部分成交 / 拆单）。"""
    order_id: int
    symbol: str
    side: str
    qty: float
    price: float
    fee: float = 0.0
    liquidity: str = "taker"     # taker 吃单 / maker 挂单
    ts: int = field(default_factory=now_ts)

    @property
    def amount(self) -> float:
        return self.price * self.qty

    def to_dict(self) -> dict:
        return {
            "order_id": int(self.order_id),
            "symbol": self.symbol,
            "side": self.side,
            "qty": _q(self.qty),
            "price": round(self.price, 6),
            "amount": round(self.amount, 2),
            "fee": round(self.fee, 4),
            "liquidity": self.liquidity,
            "ts": int(self.ts),
        }


@dataclass
class Order:
    """委托单。

    status 取值：
        pending    半自动模式下的待确认
        submitted  已报出，还没成交（挂在簿子里）
        partial    部分成交，剩余仍挂着
        filled     全部成交
        cancelled  已撤 / 用户拒绝 / 超时作废
        rejected   被通道拒绝（资金不足、价格不合法等）
    """
    id: int
    symbol: str
    name: str = ""
    side: str = "buy"          # buy / sell
    direction: str = "long"    # long 做多 | short 做空
    qty: float = 0.0
    price: float = 0.0         # 限价；市价单记 0
    order_type: str = "limit"  # limit / market
    status: str = "submitted"
    filled_qty: float = 0.0
    filled_price: float = 0.0
    filled_amount: float = 0.0   # 累计成交金额（价格×数量），用于算增量成交均价
    fee: float = 0.0
    booked_qty: float = 0.0    # 已记进本地账本的数量（防止对账时重复入账）
    reason: str = ""
    source: str = "auto"       # auto 全自动 / semi 半自动 / risk 风控 / manual 手动
    strategy: str = ""
    broker_order_id: str = ""
    created_at: int = field(default_factory=now_ts)
    updated_at: int = field(default_factory=now_ts)

    @property
    def remaining(self) -> float:
        return max(0.0, _q(self.qty - self.filled_qty))

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "name": self.name,
            "side": self.side,
            "direction": self.direction,
            "qty": _q(self.qty),
            "price": round(self.price, 6),
            "order_type": self.order_type,
            "status": self.status,
            "filled_qty": _q(self.filled_qty),
            "filled_price": round(self.filled_price, 6),
            "filled_amount": round(self.filled_amount, 2),
            "fee": round(self.fee, 4),
            "remaining": _q(self.remaining),
            "reason": self.reason,
            "source": self.source,
            "strategy": self.strategy,
            "broker_order_id": self.broker_order_id,
            "created_at": int(self.created_at),
            "updated_at": int(self.updated_at),
        }
