"""账户账本：现金、持仓、成本、已实现盈亏。

回测、模拟撮合、实盘验证共用这一套账本，保证「回测怎么算、实盘就怎么算」。
如果这三处各写一套，最后一定会出现「回测赚 20%、实盘亏 5%」的经典事故，
而且很难查是哪一段算错了。
"""
from __future__ import annotations

from ..utils import safe_float
from .models import Position


class Portfolio:
    """一个 USDT 资金账户。

    所有金额单位为 USDT，币量为小数（由风控层保证按 qty_step 取整）。
    """

    def __init__(self, cash: float = 100_000.0, leverage: float = 1.0):
        self.initial_capital = float(cash)
        self.cash = float(cash)
        # 挂单冻结的现金。本地纸面通道不需要它（下单不冻结），
        # 但接入币交所后交易所会冻结，口径必须跟着算进总资产，
        # 否则「量化平台的总资产」会比「控制台的总资产」少一笔冻结。
        self.frozen_cash = 0.0
        # ---------------- 杠杆（保证金） ----------------
        # leverage 账户杠杆倍数（1 = 不加杠杆）；debt 借款本金；
        # total_interest 累计利息。口径：总资产 = 可用 + 冻结 + 市值 - 负债。
        self.leverage = max(1.0, float(leverage or 1.0))
        self.debt = 0.0
        self.total_interest = 0.0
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
        return bool(pos and abs(pos.qty) > 1e-12)

    def update_prices(self, prices: dict[str, float]) -> None:
        """用最新价刷新持仓市值，同时更新持仓期最有利价格（移动止损要用）。

        多头 peak 记最高价；空头 peak 记最低价（谷值）。
        """
        for symbol, pos in self.positions.items():
            last = prices.get(symbol)
            if last:
                last = float(last)
                pos.last = last
                if pos.qty < 0:
                    pos.peak = min(pos.peak, last) if pos.peak > 0 else last
                elif last > pos.peak:
                    pos.peak = last

    @property
    def market_value(self) -> float:
        # 带符号：多头为正、空头为负；多空相加即净持仓市值
        return sum(p.market_value for p in self.positions.values())

    @property
    def long_value(self) -> float:
        return sum(p.market_value for p in self.positions.values() if p.qty > 0)

    @property
    def short_value(self) -> float:
        return sum(-p.market_value for p in self.positions.values() if p.qty < 0)

    @property
    def gross_value(self) -> float:
        """总敞口 = Σ|持仓数量| × 最新价（多空绝对值之和）。"""
        return sum(abs(p.market_value) for p in self.positions.values())

    @property
    def total_asset(self) -> float:
        # 口径与 SimMarket 的 /api/account 一致：可用 + 冻结 + 净持仓市值 - 负债。
        return self.cash + self.frozen_cash + self.market_value - self.debt

    @property
    def margin_ratio(self) -> float | None:
        """保证金率（%）= 权益 / 总敞口 × 100；没有持仓时返回 None。"""
        gross = self.gross_value
        if gross <= 0:
            return None
        return self.total_asset / gross * 100.0

    def available_margin(self) -> float:
        """可用保证金 = 权益 - 总敞口 / 杠杆（用于开新仓的保证金校验）。"""
        lev = max(1.0, float(self.leverage or 1.0))
        return max(0.0, self.total_asset - self.gross_value / lev)

    def is_liquidatable(self, maintenance_ratio: float) -> bool:
        """权益是否跌破维持保证金线（低于总敞口 × 维持保证金率）。"""
        gross = self.gross_value
        if gross <= 0 or maintenance_ratio <= 0:
            return False
        return self.total_asset < gross * maintenance_ratio - 1e-9

    @property
    def position_count(self) -> int:
        return sum(1 for p in self.positions.values() if abs(p.qty) > 1e-12)

    # ------------------------------------------------------------ 交易
    def _repay_debt(self) -> float:
        """用可用现金自动还款（卖出回款、成交找零之后调用）。"""
        repay = min(max(0.0, self.cash), max(0.0, self.debt))
        if repay <= 1e-9:
            return 0.0
        self.cash -= repay
        self.debt = max(0.0, self.debt - repay)
        return repay

    def accrue_interest(self, seconds: float, rate_daily: float) -> float:
        """按经过的时间对负债计息（利息计入负债，复利）。

        seconds 用市场时间（虚拟时间）的秒数，这样回测/纸面盘与
        币交所的计息口径一致：时间加速时利息也跟着走。
        """
        if self.debt <= 1e-9 or seconds <= 0 or rate_daily <= 0:
            return 0.0
        interest = self.debt * float(rate_daily) * float(seconds) / 86400.0
        if interest <= 0:
            return 0.0
        self.debt += interest
        self.total_interest += interest
        return interest

    def buy(self, symbol: str, qty: float, price: float, fee: float,
            name: str = "", ts: int = 0) -> bool:
        """开多 / 加多成交。成本按「含手续费摊薄」计算。

        杠杆规则（与 SimMarket 一致）：
            可用保证金至少 = 名义金额 / 杠杆 + 手续费；
            自有现金不够全额时差额自动借入，计入 debt。
        1 倍杠杆且无空头时 borrow 恒为 0，行为与原来完全一致。
        """
        qty = float(qty)
        price = float(price)
        if qty <= 0 or price <= 0:
            return False
        pos = self.positions.get(symbol)
        if pos and pos.qty < -1e-12:
            return False                      # 持空不能直接开多，需先平空
        notional = price * qty
        cost = notional + fee
        leverage = max(1.0, float(self.leverage or 1.0))
        own_margin = notional / leverage + fee
        if own_margin > self.available_margin() + 1e-6:
            return False
        # 自有现金不够全额时，差额自动借入
        borrow = max(0.0, cost - self.cash)
        if borrow > 1e-9:
            self.debt += borrow
            self.cash += borrow

        self.cash -= cost
        self.total_fee += fee
        self.trade_count += 1
        self.fill_count += 1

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
        # 卖出回款先还杠杆借款（不改变权益，只减少后续利息）
        self._repay_debt()
        return True

    def open_short(self, symbol: str, qty: float, price: float, fee: float,
                   name: str = "", ts: int = 0) -> bool:
        """开空 / 加空成交：卖出借来的币，回款入账，持仓记为负数。

        保证金校验与 SimMarket 一致：可用保证金 ≥ 名义/杠杆 + 手续费。
        空头不借 USDT，所以不产生 debt；盈亏在平空时结算。
        """
        qty = float(qty)
        price = float(price)
        if qty <= 0 or price <= 0:
            return False
        pos = self.positions.get(symbol)
        if pos and pos.qty > 1e-12:
            return False                      # 持多不能直接开空，需先平多
        notional = price * qty
        leverage = max(1.0, float(self.leverage or 1.0))
        own_margin = notional / leverage + fee
        if own_margin > self.available_margin() + 1e-6:
            return False

        self.cash += notional - fee
        self.total_fee += fee
        self.trade_count += 1
        self.fill_count += 1

        if pos and pos.qty < -1e-12:
            old_abs = abs(pos.qty)
            new_abs = old_abs + qty
            pos.avg_cost = (pos.avg_cost * old_abs + price * qty) / new_abs
            pos.qty = -new_abs
            pos.last = price
            pos.peak = min(pos.peak, price) if pos.peak > 0 else price
            if name:
                pos.name = name
        else:
            self.positions[symbol] = Position(
                symbol=symbol, name=name, qty=-qty, avg_cost=price,
                last=price, peak=price, opened_at=ts or 0,
            )
        self._repay_debt()
        return True

    def cover(self, symbol: str, qty: float, price: float, fee: float) -> bool:
        """平空 / 减空：用现金买回，按 (开空均价 - 买回价) 结算已实现盈亏。"""
        pos = self.positions.get(symbol)
        if not pos or pos.qty >= -1e-12:
            return False
        qty = float(min(qty, abs(pos.qty)))
        if qty <= 0:
            return False
        cost = price * qty + fee
        if cost > self.cash + 1e-6:
            return False
        self.realized_pnl += (pos.avg_cost - price) * qty - fee
        self.cash -= cost
        self.total_fee += fee
        self.trade_count += 1
        self.fill_count += 1
        pos.qty += qty
        pos.last = price
        if abs(pos.qty) <= 1e-12:
            self.positions.pop(symbol, None)
        self._repay_debt()
        return True

    # ------------------------------------------------------------ 对账
    def apply_account(self, account: dict) -> bool:
        """用交易所的账户快照覆盖本地账本。接入币交所时专用。

        为什么是「覆盖」而不是「合并」
        ------------------------------
        本地账本只知道自己下过的单。交易所那边可能还有：
        别的程序/手动交易下的单、管理员在控制台做的注资与重置、
        上一次会话留下的持仓。两边一合并，只会算出第三个数字。

        所以规则很简单：**账户以交易所为准**。
        本地账本只负责「策略要下单时该用多少钱」，不再自己记账算钱。
        策略的成交统计（trade_count / fill_count）保留本地口径，
        那是「这次跑了多少」的指标，不是余额。
        """
        if not isinstance(account, dict):
            return False
        raw_cash = account.get("cash")
        if raw_cash is None:
            return False
        cash = safe_float(raw_cash, float("nan"))
        if cash != cash:                 # NaN = 解析失败
            return False

        self.cash = cash
        self.frozen_cash = max(0.0, safe_float(account.get("frozen_cash")))
        initial = safe_float(account.get("initial_capital"))
        if initial > 0:
            self.initial_capital = initial
        if account.get("realized_pnl") is not None:
            self.realized_pnl = safe_float(account.get("realized_pnl"))
        if account.get("total_fee") is not None:
            self.total_fee = safe_float(account.get("total_fee"))
        # 杠杆字段同样以交易所为准（旧版 /api/account 没有这些字段时保持原值）
        if account.get("leverage") is not None:
            self.leverage = max(1.0, safe_float(account.get("leverage"), 1.0))
        if account.get("debt") is not None:
            self.debt = max(0.0, safe_float(account.get("debt")))
        if account.get("total_interest") is not None:
            self.total_interest = safe_float(account.get("total_interest"))

        merged: dict[str, Position] = {}
        for item in account.get("positions") or []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").strip()
            qty = safe_float(item.get("qty"))
            if not symbol or abs(qty) <= 1e-12:
                continue
            old = self.positions.get(symbol)
            avg_cost = safe_float(item.get("avg_cost"))
            last = safe_float(item.get("last")) or avg_cost
            # 交易所不给 peak（它不管移动止损），沿用本地记过的极值，
            # 否则每次对账都会把「持仓期最高/最低价」冲掉，移动止损就失效了
            old_peak = old.peak if (old and (old.qty < 0) == (qty < 0)) else 0.0
            if qty > 0:
                peak = max(safe_float(item.get("peak")), last, avg_cost, old_peak)
            else:
                candidates = [v for v in (safe_float(item.get("peak")), last,
                                          avg_cost, old_peak) if v > 0]
                peak = min(candidates) if candidates else last
            merged[symbol] = Position(
                symbol=symbol,
                name=str(item.get("name") or (old.name if old else "")),
                qty=qty,
                avg_cost=avg_cost,
                last=last,
                peak=peak,
                opened_at=int(safe_float(item.get("opened_at")))
                or (old.opened_at if old else 0),
            )
        # 交易所已经没有的币，本地也必须清掉（否则持仓数对不上）
        self.positions = merged
        return True

    # ------------------------------------------------------------ 存档 / 恢复
    def to_state(self) -> dict:
        """压成可落盘的字典。

        注意用「原始精度」而不是 snapshot() 里的两位小数：
        存档是要被恢复回去继续算账的，四舍五入到分会让对账慢慢跑偏。
        """
        return {
            "initial_capital": round(self.initial_capital, 8),
            "cash": round(self.cash, 8),
            "frozen_cash": round(self.frozen_cash, 8),
            "realized_pnl": round(self.realized_pnl, 8),
            "total_fee": round(self.total_fee, 8),
            "leverage": round(self.leverage, 2),
            "debt": round(self.debt, 8),
            "total_interest": round(self.total_interest, 8),
            "trade_count": int(self.trade_count),
            "fill_count": int(self.fill_count),
            "positions": [{
                "symbol": p.symbol,
                "name": p.name,
                "qty": p.qty,
                "avg_cost": p.avg_cost,
                "last": p.last,
                "peak": p.peak,
                "opened_at": int(p.opened_at or 0),
            } for p in self.positions.values() if abs(p.qty) > 1e-12],
        }

    @classmethod
    def from_state(cls, state: dict) -> "Portfolio | None":
        """按存档重建账户；存档不可用（缺字段 / 金额离谱）时返回 None。

        返回 None 是刻意设计：调用方拿到 None 就当新账户开，
        而不是带着一份可疑的现金余额去下单。
        """
        if not isinstance(state, dict):
            return None
        initial = safe_float(state.get("initial_capital"))
        raw_cash = state.get("cash")
        if initial <= 0 or raw_cash is None:
            return None
        cash = safe_float(raw_cash, float("nan"))
        if cash != cash or cash < -1e-6:        # NaN = 解析失败，别把余额读成 0
            return None

        pf = cls(initial)
        pf.cash = cash
        pf.frozen_cash = max(0.0, safe_float(state.get("frozen_cash")))
        pf.realized_pnl = safe_float(state.get("realized_pnl"))
        pf.total_fee = safe_float(state.get("total_fee"))
        pf.leverage = max(1.0, safe_float(state.get("leverage"), 1.0))
        pf.debt = max(0.0, safe_float(state.get("debt")))
        pf.total_interest = max(0.0, safe_float(state.get("total_interest")))
        pf.trade_count = int(safe_float(state.get("trade_count")))
        pf.fill_count = int(safe_float(state.get("fill_count")))

        for item in state.get("positions") or []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").strip()
            qty = safe_float(item.get("qty"))
            if not symbol or abs(qty) <= 1e-12:
                continue
            avg_cost = safe_float(item.get("avg_cost"))
            last = safe_float(item.get("last")) or avg_cost
            raw_peak = safe_float(item.get("peak"))
            if qty > 0:
                peak = max(raw_peak, last, avg_cost)
            else:
                candidates = [v for v in (raw_peak, last, avg_cost) if v > 0]
                peak = min(candidates) if candidates else last
            pf.positions[symbol] = Position(
                symbol=symbol,
                name=str(item.get("name") or ""),
                qty=qty,
                avg_cost=avg_cost,
                last=last,
                peak=peak,
                opened_at=int(safe_float(item.get("opened_at"))),
            )
        return pf

    # ------------------------------------------------------------ 输出
    def snapshot(self) -> dict:
        positions = [p.to_dict() for p in self.positions.values() if abs(p.qty) > 1e-12]
        positions.sort(key=lambda x: -abs(x["market_value"]))
        total = self.total_asset
        total_pnl = total - self.initial_capital
        long_value = round(self.long_value, 2)
        short_value = round(self.short_value, 2)
        gross_value = round(self.gross_value, 2)
        available = self.available_margin()
        return {
            "cash": round(self.cash, 2),
            "frozen_cash": round(self.frozen_cash, 2),
            "market_value": round(self.market_value, 2),
            "long_value": long_value,
            "short_value": short_value,
            "gross_value": gross_value,
            "total_asset": round(total, 2),
            "initial_capital": round(self.initial_capital, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl / self.initial_capital * 100, 2)
            if self.initial_capital else 0.0,
            "realized_pnl": round(self.realized_pnl, 2),
            "total_fee": round(self.total_fee, 4),
            # ---------------- 杠杆（保证金）字段 ----------------
            "leverage": round(self.leverage, 2),
            "debt": round(self.debt, 2),
            "total_interest": round(self.total_interest, 4),
            "margin_ratio": round(self.margin_ratio, 2)
            if self.margin_ratio is not None else None,
            "available_margin": round(available, 2),
            "buying_power": round(available * self.leverage, 2),
            "position_count": self.position_count,
            "trade_count": self.trade_count,
            "fill_count": self.fill_count,
            "positions": positions,
        }
