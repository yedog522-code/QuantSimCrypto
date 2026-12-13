"""账户账本：现金、持仓、成本、已实现盈亏。

回测、模拟撮合、实盘验证共用这一套账本，保证「回测怎么算、实盘就怎么算」。
如果这三处各写一套，最后一定会出现「回测赚 20%、实盘亏 5%」的经典事故，
而且很难查是哪一段算错了。
"""
from __future__ import annotations

from .models import Position


class Portfolio:
    """一个 USDT 资金账户。

    所有金额单位为 USDT，币量为小数（由风控层保证按 qty_step 取整）。
    """

    def __init__(self, cash: float = 100_000.0):
        self.initial_capital = float(cash)
        self.cash = float(cash)
        self.positions: dict[str, Position] = {}
        self.realized_pnl = 0.0     # 已实现盈亏（已扣手续费）
        self.total_fee = 0.0
        self.trade_count = 0
        self.fill_count = 0

    # ------------------------------------------------------------ 估值
    def position(self, symbol: str) -> Position | None:
        return self.positions.get(symbol)

    def has_position(self, symbol: str) -> bool:
        pos = self.positions.get(symbol)
        return bool(pos and pos.qty > 0)

    def update_prices(self, prices: dict[str, float]) -> None:
        """用最新价刷新持仓市值，同时更新持仓期最高价（移动止损要用）。"""
        for symbol, pos in self.positions.items():
            last = prices.get(symbol)
            if last:
                pos.last = float(last)
                if last > pos.peak:
                    pos.peak = float(last)

    @property
    def market_value(self) -> float:
        return sum(p.market_value for p in self.positions.values())

    @property
    def total_asset(self) -> float:
        return self.cash + self.market_value

    @property
    def position_count(self) -> int:
        return sum(1 for p in self.positions.values() if p.qty > 0)

    # ------------------------------------------------------------ 交易
    def buy(self, symbol: str, qty: float, price: float, fee: float,
            name: str = "", ts: int = 0) -> bool:
        """买入成交。成本按「含手续费摊薄」计算。"""
        qty = float(qty)
        price = float(price)
        if qty <= 0 or price <= 0:
            return False
        cost = price * qty + fee
        if cost > self.cash + 1e-6:
            return False

        self.cash -= cost
        self.total_fee += fee
        self.trade_count += 1
        self.fill_count += 1

        pos = self.positions.get(symbol)
        if pos and pos.qty > 0:
            total_qty = pos.qty + qty
            pos.avg_cost = (pos.cost_value + cost) / total_qty
            pos.qty = total_qty
            pos.last = price
            pos.peak = max(pos.peak, price)
            if name:
                pos.name = name
        else:
            self.positions[symbol] = Position(
                symbol=symbol, name=name, qty=qty, avg_cost=cost / qty,
                last=price, peak=price, opened_at=ts or 0,
            )
        return True

    def sell(self, symbol: str, qty: float, price: float, fee: float) -> bool:
        """卖出成交，结算已实现盈亏。

        允许部分卖出：币圈没有「整手」概念，卖一半、卖 30% 都是常规操作。
        """
        pos = self.positions.get(symbol)
        if not pos or pos.qty <= 0:
            return False
        qty = float(min(qty, pos.qty))
        if qty <= 0:
            return False

        proceeds = price * qty - fee
        self.realized_pnl += (price - pos.avg_cost) * qty - fee
        self.cash += proceeds
        self.total_fee += fee
        self.trade_count += 1
        self.fill_count += 1

        pos.qty -= qty
        pos.last = price
        if pos.qty <= 1e-12:
            self.positions.pop(symbol, None)
        return True

    # ------------------------------------------------------------ 输出
    def snapshot(self) -> dict:
        positions = [p.to_dict() for p in self.positions.values() if p.qty > 0]
        positions.sort(key=lambda x: -x["market_value"])
        total = self.total_asset
        total_pnl = total - self.initial_capital
        return {
            "cash": round(self.cash, 2),
            "market_value": round(self.market_value, 2),
            "total_asset": round(total, 2),
            "initial_capital": round(self.initial_capital, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl / self.initial_capital * 100, 2)
            if self.initial_capital else 0.0,
            "realized_pnl": round(self.realized_pnl, 2),
            "total_fee": round(self.total_fee, 4),
            "position_count": self.position_count,
            "trade_count": self.trade_count,
            "fill_count": self.fill_count,
            "positions": positions,
        }
