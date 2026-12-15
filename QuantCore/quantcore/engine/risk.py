"""风控模块：所有「能不能买、买多少、要不要强制卖」的判断都在这里。

设计原则：策略可以激进，风控必须保守。策略说买，风控说不行，就不买。
这一层是唯一能动用资金规模的地方，回测与实盘共用同一套规则，
保证「回测赚的钱」和「实盘能赚的钱」是同一套逻辑。

各项限制（可在 config.json 的 risk 段调整）：
    max_positions          最多同时持有几个币种，防止撒胡椒面
    max_position_pct       单个币种市值占总资产上限，防止押注单币
    max_order_pct          单笔委托金额占总资产上限
    stop_loss_pct          浮亏超限强制卖出
    take_profit_pct        浮盈超限落袋为安
    trailing_stop_pct      从持仓最高点回撤超限离场（0 = 关闭）
    trailing_trigger_pct   浮盈超过该比例后才启用移动止损
    max_daily_loss_pct     当日亏损超限，当天不再开新仓
    min_cash_pct           始终留存的现金比例
    qty_step               下单数量最小步长（0.0001 BTC / 1 DOGE）
    min_notional           单笔最小名义金额，太小的单没意义还浪费手续费
"""
from __future__ import annotations

from ..core.models import Signal
from ..core.portfolio import Portfolio
from ..utils import floor_step, safe_float


class RiskManager:
    def __init__(self, risk_conf: dict | None = None):
        conf = risk_conf or {}
        self.max_positions = max(1, int(safe_float(conf.get("max_positions"), 4)))
        self.max_position_pct = safe_float(conf.get("max_position_pct"), 0.30)
        self.max_order_pct = safe_float(conf.get("max_order_pct"), 0.25)
        self.stop_loss_pct = safe_float(conf.get("stop_loss_pct"), 0.06)
        self.take_profit_pct = safe_float(conf.get("take_profit_pct"), 0.20)
        self.trailing_stop_pct = safe_float(conf.get("trailing_stop_pct"), 0.12)
        self.trailing_trigger_pct = safe_float(conf.get("trailing_trigger_pct"), 0.10)
        self.max_daily_loss_pct = safe_float(conf.get("max_daily_loss_pct"), 0.08)
        self.min_cash_pct = safe_float(conf.get("min_cash_pct"), 0.05)
        self.qty_step = max(1e-8, safe_float(conf.get("qty_step"), 0.0001))
        self.min_notional = max(0.0, safe_float(conf.get("min_notional"), 10.0))

    # ------------------------------------------------------------ 规则说明
    def describe(self) -> dict:
        return {
            "max_positions": self.max_positions,
            "max_position_pct": round(self.max_position_pct * 100, 1),
            "max_order_pct": round(self.max_order_pct * 100, 1),
            "stop_loss_pct": round(self.stop_loss_pct * 100, 1),
            "take_profit_pct": round(self.take_profit_pct * 100, 1),
            "trailing_stop_pct": round(self.trailing_stop_pct * 100, 1),
            "trailing_trigger_pct": round(self.trailing_trigger_pct * 100, 1),
            "max_daily_loss_pct": round(self.max_daily_loss_pct * 100, 1),
            "min_cash_pct": round(self.min_cash_pct * 100, 1),
            "qty_step": self.qty_step,
            "min_notional": self.min_notional,
        }

    # ------------------------------------------------------------ 买入
    def plan_buy(self, portfolio: Portfolio, signal: Signal,
                 price: float) -> tuple[float, str]:
        """计算这笔买入能买多少币。

        返回 (qty, 说明)。qty 为 0 时，说明里是拒绝原因。

        杠杆的接入方式：只放大「可用购买力」和名义仓位上限，
        风控比例本身（max_position_pct / max_order_pct / 止损 / 熔断）不变。
        即 3 倍杠杆下：单币上限 = 总资产 × 30% × 3，单笔上限 = 总资产 × 25% × 3，
        但现金底线仍按权益的 min_cash_pct 保留，且最多只能把 (现金-底线) 放大 3 倍。
        """
        price = safe_float(price)
        if price <= 0:
            return 0.0, "没有可用价格"

        symbol = signal.symbol
        total = portfolio.total_asset
        if total <= 0:
            return 0.0, "账户无资产"

        leverage = max(1.0, float(getattr(portfolio, "leverage", 1.0) or 1.0))
        lev_tag = f"×{leverage:g}x" if leverage > 1.0 else ""

        # 1) 持仓数量上限（已有持仓的币种不算新增名额）
        existing = portfolio.position(symbol)
        if existing and existing.qty < -1e-12:
            return 0.0, "当前持有空头仓位，请先平空再做多"
        if not existing and portfolio.position_count >= self.max_positions:
            return 0.0, f"已持有 {portfolio.position_count} 个币种，达到上限 {self.max_positions}"

        # 2) 单币市值上限（杠杆倍数放大名义仓位上限）
        cap_by_position = total * self.max_position_pct * leverage
        held_value = existing.market_value if existing and existing.qty > 0 else 0.0
        room_by_position = cap_by_position - held_value
        if room_by_position <= self.min_notional:
            return 0.0, (f"该币仓位已达上限（占总资产 {self.max_position_pct*100:.0f}%"
                         f"{lev_tag}）")

        # 3) 单笔委托上限
        cap_by_order = total * self.max_order_pct * leverage

        # 4) 可用购买力（保留最低现金；杠杆放大可开名义仓位）
        cash_floor = total * self.min_cash_pct
        usable_cash = max(0.0, portfolio.cash - cash_floor)
        buying_power = usable_cash * leverage
        if buying_power <= self.min_notional:
            return 0.0, "可用现金不足（需保留最低现金比例）"

        budget = min(cap_by_order, room_by_position, buying_power)
        qty = floor_step(budget / price, self.qty_step)
        if qty <= 0 or qty * price < self.min_notional:
            return 0.0, (f"预算 {budget:,.0f} USDT 不足最小下单金额 "
                         f"{self.min_notional:,.0f}（步长 {self.qty_step}）")

        lev_note = f"（{leverage:g}x 杠杆）" if leverage > 1 else ""
        return qty, f"按预算 {budget:,.0f} USDT{lev_note} 买入 {qty:g} 个"

    # ------------------------------------------------------------ 做空
    def plan_short(self, portfolio: Portfolio, signal: Signal,
                   price: float) -> tuple[float, str]:
        """计算这笔做空能开多少币。与 plan_buy 对称，但用「可用保证金」算购买力。

        风控上限同样按杠杆放大：单币/单笔上限 = 总资产 × 比例 × 杠杆；
        可用保证金 = 权益 - 总敞口/杠杆，再扣掉最低现金底线。
        """
        price = safe_float(price)
        if price <= 0:
            return 0.0, "没有可用价格"
        symbol = signal.symbol
        total = portfolio.total_asset
        if total <= 0:
            return 0.0, "账户无资产"

        leverage = max(1.0, float(getattr(portfolio, "leverage", 1.0) or 1.0))
        lev_tag = f"×{leverage:g}x" if leverage > 1.0 else ""
        existing = portfolio.position(symbol)
        if existing and existing.qty > 1e-12:
            return 0.0, "当前持有多头仓位，请先平多再做空"
        if not existing and portfolio.position_count >= self.max_positions:
            return 0.0, f"已持有 {portfolio.position_count} 个币种，达到上限 {self.max_positions}"

        cap_by_position = total * self.max_position_pct * leverage
        held_value = abs(existing.market_value) if existing and existing.qty < 0 else 0.0
        room_by_position = cap_by_position - held_value
        if room_by_position <= self.min_notional:
            return 0.0, (f"该币空头仓位已达上限（占总资产 {self.max_position_pct*100:.0f}%"
                         f"{lev_tag}）")
        cap_by_order = total * self.max_order_pct * leverage

        cash_floor = total * self.min_cash_pct
        available = max(0.0, portfolio.available_margin() - cash_floor)
        buying_power = available * leverage
        if buying_power <= self.min_notional:
            return 0.0, "可用保证金不足（需保留最低现金比例）"

        budget = min(cap_by_order, room_by_position, buying_power)
        qty = floor_step(budget / price, self.qty_step)
        if qty <= 0 or qty * price < self.min_notional:
            return 0.0, (f"预算 {budget:,.0f} USDT 不足最小下单金额 "
                         f"{self.min_notional:,.0f}（步长 {self.qty_step}）")
        lev_note = f"（{leverage:g}x 杠杆）" if leverage > 1 else ""
        return qty, f"按预算 {budget:,.0f} USDT{lev_note} 做空 {qty:g} 个"

    def plan_cover(self, portfolio: Portfolio, symbol: str, ratio: float = 1.0) -> float:
        """计算平空数量（返回正数，表示要买回多少个币）。"""
        pos = portfolio.position(symbol)
        if not pos or pos.qty >= -1e-12:
            return 0.0
        total_abs = abs(pos.qty)
        ratio = max(0.0, min(1.0, float(ratio)))
        if ratio >= 1.0:
            return float(total_abs)
        qty = floor_step(total_abs * ratio, self.qty_step)
        if qty <= 0:
            qty = total_abs
        return float(min(qty, total_abs))

    # ------------------------------------------------------------ 卖出
    def plan_sell(self, portfolio: Portfolio, symbol: str, ratio: float = 1.0) -> float:
        """计算卖出数量。ratio=1.0 表示全部卖出。"""
        pos = portfolio.position(symbol)
        if not pos or pos.qty <= 0:
            return 0.0
        ratio = max(0.0, min(1.0, float(ratio)))
        if ratio >= 1.0:
            return float(pos.qty)
        qty = floor_step(pos.qty * ratio, self.qty_step)
        if qty <= 0:
            # 不足一个步长的零头，一次性清掉，避免留下永远卖不掉的尘埃仓位
            qty = pos.qty
        return float(min(qty, pos.qty))

    # ------------------------------------------------------------ 强制止损止盈
    def check_stops(self, portfolio: Portfolio) -> list[dict]:
        """检查所有持仓是否触发止损/止盈/移动止损（多头和空头都检查）。

        每项形如：
            {"symbol":..., "direction": "long"|"short", "qty": 正数,
             "reason":..., "kind": "stop_loss"}
        """
        triggers: list[dict] = []
        for symbol, pos in list(portfolio.positions.items()):
            if abs(pos.qty) <= 1e-12 or pos.avg_cost <= 0 or pos.last <= 0:
                continue
            is_short = pos.qty < 0
            direction = "short" if is_short else "long"
            pnl_ratio = pos.pnl_pct            # 已按多空方向算好：(现价-成本)*符号qty / 成本
            if is_short:
                # 空头的 peak 是最低价（谷值）：价格跌得越低浮盈越多
                peak_gain = (pos.avg_cost - pos.peak) / pos.avg_cost if pos.peak > 0 else 0.0
            else:
                peak_gain = (pos.peak - pos.avg_cost) / pos.avg_cost if pos.peak > 0 else 0.0
            close_qty = (self.plan_cover(portfolio, symbol, 1.0) if is_short
                         else self.plan_sell(portfolio, symbol, 1.0))
            side_text = "空头" if is_short else "多头"

            if self.stop_loss_pct > 0 and pnl_ratio <= -self.stop_loss_pct:
                triggers.append({
                    "symbol": symbol, "name": pos.name, "direction": direction,
                    "qty": close_qty, "kind": "stop_loss",
                    "reason": f"触发{side_text}止损：浮亏 {pnl_ratio*100:.2f}%"
                              f"（阈值 -{self.stop_loss_pct*100:.1f}%）",
                })
            elif self.take_profit_pct > 0 and pnl_ratio >= self.take_profit_pct:
                triggers.append({
                    "symbol": symbol, "name": pos.name, "direction": direction,
                    "qty": close_qty, "kind": "take_profit",
                    "reason": f"触发{side_text}止盈：浮盈 {pnl_ratio*100:.2f}%"
                              f"（阈值 +{self.take_profit_pct*100:.1f}%）",
                })
            elif self.trailing_stop_pct > 0 and peak_gain >= self.trailing_trigger_pct:
                if is_short:
                    hit = pos.last >= pos.peak * (1 + self.trailing_stop_pct)
                    rebound = (pos.last - pos.peak) / pos.peak * 100 if pos.peak else 0.0
                    detail = f"从最低点 {pos.peak:.4f} 反弹 {rebound:.2f}%"
                else:
                    hit = pos.last <= pos.peak * (1 - self.trailing_stop_pct)
                    drawdown = (pos.peak - pos.last) / pos.peak * 100 if pos.peak else 0.0
                    detail = f"从最高点 {pos.peak:.4f} 回撤 {drawdown:.2f}%"
                if hit:
                    triggers.append({
                        "symbol": symbol, "name": pos.name, "direction": direction,
                        "qty": close_qty, "kind": "trailing_stop",
                        "reason": f"触发{side_text}移动止损：{detail}"
                                  f"（阈值 {self.trailing_stop_pct*100:.1f}%）",
                    })
        return triggers

    # ------------------------------------------------------------ 当日亏损熔断
    def daily_loss_breached(self, portfolio: Portfolio, day_start_asset: float) -> bool:
        if day_start_asset <= 0 or self.max_daily_loss_pct <= 0:
            return False
        drawdown = (portfolio.total_asset - day_start_asset) / day_start_asset
        return drawdown <= -self.max_daily_loss_pct

    # ------------------------------------------------------------ 排序
    @staticmethod
    def rank_buys(signals: list[Signal]) -> list[Signal]:
        """买入信号按强度降序，资金有限时先买最强的。"""
        return sorted(signals, key=lambda s: -s.score)

    @staticmethod
    def rank_shorts(signals: list[Signal]) -> list[Signal]:
        """做空信号按强度降序（与买入同一套排序规则）。"""
        return sorted(signals, key=lambda s: -s.score)
