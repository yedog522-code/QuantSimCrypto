"""回测引擎：用历史行情把策略「彩排」一遍。

撮合约定（刻意保守，避免回测虚高）：

    * 信号在「这根 K 线收盘」产生，在「下一根开盘」成交
      —— 这样不存在未来函数，也不会出现「用收盘价算出信号、又用同一个收盘价成交」
      这种过于理想的情况。
    * 成交价叠加滑点，手续费按 taker 费率扣（主动成交就是这个价）
    * 止损 / 止盈用当根的 high / low 判断，成交价取触发价；
      如果跳空越过触发价，就按开盘价成交（该亏的躲不掉）
    * 同一根 K 线里先处理卖出（释放资金），再处理买入
    * 买入按信号强度从高到低排队，资金用完即止

注意：这是「K 线级」回测，不模拟盘口逐笔撮合与部分成交。
真实收益通常略低于回测，因为真实盘口深度、滑点分布、极端行情无法完全复现。
想看「能不能成交」，用实盘验证模式（本地订单簿撮合）更接近真实。
"""
from __future__ import annotations

from ..core.models import Bar, Signal
from ..core.portfolio import Portfolio
from ..strategies.base import Strategy
from ..utils import safe_float, ts_to_day, ts_to_str
from .costs import apply_slippage, calc_fee
from .metrics import compute_metrics
from .risk import RiskManager


class BacktestEngine:
    def __init__(self, risk_conf: dict | None = None, fee_conf: dict | None = None,
                 periods_per_year: int = 8760, leverage_conf: dict | None = None):
        self.risk = RiskManager(risk_conf)
        self.fee_conf = fee_conf or {}
        self.periods_per_year = max(1, int(periods_per_year))
        lev = leverage_conf or {}
        self.borrow_rate_daily = max(0.0, safe_float(lev.get("borrow_rate_daily"), 0.0005))
        self.maintenance_ratio = max(0.0, min(0.5, safe_float(lev.get("maintenance_ratio"), 0.005)))

    # ------------------------------------------------------------ 主流程
    def run(self, strategy: Strategy, bars_map: dict[str, list[Bar]],
            capital: float = 100_000.0,
            names: dict[str, str] | None = None,
            leverage: float = 1.0) -> dict:
        """跑一次回测。

        Args:
            strategy: 策略实例
            bars_map: {交易对: K线列表}
            capital:  初始资金
            names:    {交易对: 名称}，用于展示
            leverage: 杠杆倍数（1 = 不加杠杆；>1 时借款计息、跌破维持保证金线强平）

        Returns:
            含绩效指标、净值曲线、回撤序列、成交明细的结果字典
        """
        names = names or {}
        leverage = max(1.0, safe_float(leverage, 1.0))
        bars_map = {s: sorted(b, key=lambda x: x.ts) for s, b in bars_map.items() if b}
        if not bars_map:
            return self._empty_result(capital, "没有可用的历史行情", leverage)

        index_of: dict[str, dict[int, int]] = {
            sym: {bar.ts: i for i, bar in enumerate(bars)} for sym, bars in bars_map.items()
        }
        all_ts = sorted({bar.ts for bars in bars_map.values() for bar in bars})
        if len(all_ts) < 30:
            return self._empty_result(capital, "历史数据太少（不足 30 根 K 线）", leverage)

        portfolio = Portfolio(capital, leverage=leverage)
        equity_curve: list[dict] = []
        trades: list[dict] = []
        pending: list[Signal] = []       # 上一根收盘产生、等下一根开盘执行
        last_close: dict[str, float] = {}
        day_start_asset = capital
        current_day = ts_to_day(all_ts[0])
        halted_days = 0
        halted_today = False
        liquidated_count = 0
        prev_ts = all_ts[0]

        for ts in all_ts:
            # ---------- 0. 跨日 + 负债按虚拟时间计息 ----------
            portfolio.accrue_interest(max(0, ts - prev_ts), self.borrow_rate_daily)
            prev_ts = ts
            day = ts_to_day(ts)
            if day != current_day:
                current_day = day
                day_start_asset = portfolio.total_asset
                halted_today = False

            # ---------- 1. 本根 K 线的开盘价 ----------
            opens: dict[str, float] = {}
            bars_now: dict[str, Bar] = {}
            for sym, bars in bars_map.items():
                idx = index_of[sym].get(ts)
                if idx is not None:
                    bars_now[sym] = bars[idx]
                    opens[sym] = bars[idx].open

            # 先按开盘价重估资产，买入预算才准确
            if opens:
                portfolio.update_prices(opens)

            # ---------- 2. 执行上一根排队的信号（开盘成交） ----------
            sells = [s for s in pending if s.action == "sell"]
            covers = [s for s in pending if s.action == "cover"]
            buys = [s for s in pending if s.action == "buy"]
            shorts = [s for s in pending if s.action == "short"]
            pending = []

            for sig in sells:
                price = opens.get(sig.symbol, 0.0)
                qty = self.risk.plan_sell(portfolio, sig.symbol, 1.0)
                if price > 0 and qty > 0:
                    self._do_sell(portfolio, sig.symbol, qty, price,
                                  sig.reason, trades, names, ts)

            for sig in covers:
                price = opens.get(sig.symbol, 0.0)
                qty = self.risk.plan_cover(portfolio, sig.symbol, 1.0)
                if price > 0 and qty > 0:
                    self._do_cover(portfolio, sig.symbol, qty, price,
                                   sig.reason, trades, names, ts)

            if not halted_today:
                for sig in self.risk.rank_buys(buys):
                    price = opens.get(sig.symbol, 0.0)
                    if price <= 0:
                        continue
                    qty, _note = self.risk.plan_buy(portfolio, sig, price)
                    if qty <= 0:
                        continue
                    self._do_buy(portfolio, sig.symbol, qty, price,
                                 sig.reason, trades, names, ts, strategy.key)

                for sig in self.risk.rank_shorts(shorts):
                    price = opens.get(sig.symbol, 0.0)
                    if price <= 0:
                        continue
                    qty, _note = self.risk.plan_short(portfolio, sig, price)
                    if qty <= 0:
                        continue
                    self._do_short(portfolio, sig.symbol, qty, price,
                                   sig.reason, trades, names, ts, strategy.key)

            # ---------- 3. 盘中止损 / 止盈（用当根 high / low 判断，多空通用） ----------
            for trig in self.risk.check_stops(portfolio):
                bar = bars_now.get(trig["symbol"])
                if not bar or trig["qty"] <= 0:
                    continue
                price = self._stop_fill_price(trig, bar, portfolio)
                if price > 0:
                    if trig.get("direction") == "short":
                        self._do_cover(portfolio, trig["symbol"], trig["qty"], price,
                                       trig["reason"], trades, names, ts)
                    else:
                        self._do_sell(portfolio, trig["symbol"], trig["qty"], price,
                                      trig["reason"], trades, names, ts)

            # ---------- 4. 收盘价重估 + 更新持仓极值 ----------
            closes: dict[str, float] = {}
            for sym, bar in bars_now.items():
                closes[sym] = bar.close
                last_close[sym] = bar.close
            portfolio.update_prices({**last_close, **closes})
            # 用最高/最低价更新极值，供移动止损使用（下一根才生效，避免同根内先后顺序歧义）
            for sym, bar in bars_now.items():
                pos = portfolio.position(sym)
                if not pos:
                    continue
                if pos.qty < 0:
                    if pos.peak <= 0 or bar.low < pos.peak:
                        pos.peak = bar.low
                elif bar.high > pos.peak:
                    pos.peak = bar.high

            # ---------- 4.5 维持保证金检查：跌破强平线就全部平仓（多空都平） ----------
            if portfolio.is_liquidatable(self.maintenance_ratio):
                for sym in list(portfolio.positions.keys()):
                    pos = portfolio.position(sym)
                    bar = bars_now.get(sym)
                    price = bar.close if bar else last_close.get(sym, 0.0)
                    if not pos or abs(pos.qty) <= 1e-12 or price <= 0:
                        continue
                    if pos.qty > 0:
                        self._do_sell(portfolio, sym, pos.qty, price,
                                      "保证金不足，强制平仓", trades, names, ts)
                    else:
                        self._do_cover(portfolio, sym, abs(pos.qty), price,
                                       "保证金不足，强制平仓", trades, names, ts)
                liquidated_count += 1
                halted_today = True

            # ---------- 5. 记录净值 ----------
            equity_curve.append({
                "ts": ts,
                "date": ts_to_str(ts),
                "total": round(portfolio.total_asset, 2),
                "cash": round(portfolio.cash, 2),
                "market_value": round(portfolio.market_value, 2),
            })

            # ---------- 6. 当日熔断 ----------
            if self.risk.daily_loss_breached(portfolio, day_start_asset):
                if not halted_today:
                    halted_today = True
                    halted_days += 1

            # ---------- 7. 策略评估（收盘），信号排队到下一根 ----------
            for sym, bars in bars_map.items():
                idx = index_of[sym].get(ts)
                if idx is None or idx < strategy.warmup:
                    continue
                pos = portfolio.position(sym)
                pos_view = None
                if pos and abs(pos.qty) > 1e-12:
                    pos_view = {"qty": pos.qty, "abs_qty": abs(pos.qty),
                                "direction": pos.direction,
                                "avg_cost": pos.avg_cost,
                                "pnl_pct": pos.pnl_pct}
                try:
                    sig = strategy.evaluate(sym, bars, pos_view, index=idx)
                except Exception:
                    continue  # 单个币种算错不影响整体回测
                if not sig:
                    continue
                action = (sig.action or "").lower()
                if action == "sell" and pos_view and pos_view["direction"] == "long":
                    pending.append(sig)
                elif action == "cover" and pos_view and pos_view["direction"] == "short":
                    pending.append(sig)
                elif action == "buy" and not pos_view:
                    pending.append(sig)
                elif action == "short" and not pos_view:
                    pending.append(sig)

        benchmark = self._benchmark(bars_map, index_of, all_ts, capital)
        metrics = compute_metrics(equity_curve, trades, capital,
                                  self.periods_per_year, benchmark)

        return {
            "ok": True,
            "strategy": strategy.describe(),
            "metrics": metrics,
            "equity_curve": equity_curve,
            "benchmark_curve": benchmark,
            "trades": trades[-400:],
            "trade_total": len(trades),
            "final": portfolio.snapshot(),
            "bars_used": len(all_ts),
            "symbols": sorted(bars_map.keys()),
            "names": {s: names.get(s, "") for s in bars_map},
            "halted_days": halted_days,
            "leverage": leverage,
            "liquidations": liquidated_count,
        }

    # ------------------------------------------------------------ 成交价
    def _stop_fill_price(self, trig: dict, bar: Bar, portfolio: Portfolio) -> float:
        """止损/止盈的成交价。

        跳空时按开盘价成交：止损单挂在 100，结果开盘直接 90，
        现实里就是 90 成交，不能假装 100 卖出。
        """
        pos = portfolio.position(trig["symbol"])
        if not pos:
            return 0.0
        is_short = trig.get("direction") == "short"
        kind = trig.get("kind")
        if kind == "stop_loss":
            if is_short:
                level = pos.avg_cost * (1 + self.risk.stop_loss_pct)
                if bar.high < level:
                    return 0.0
                return max(bar.open, level)
            level = pos.avg_cost * (1 - self.risk.stop_loss_pct)
            if bar.low > level:
                return 0.0
            return min(bar.open, level)
        if kind == "take_profit":
            if is_short:
                level = pos.avg_cost * (1 - self.risk.take_profit_pct)
                if bar.low > level:
                    return 0.0
                return min(bar.open, level)
            level = pos.avg_cost * (1 + self.risk.take_profit_pct)
            if bar.high < level:
                return 0.0
            return max(bar.open, level)
        if kind == "trailing_stop":
            if is_short:
                level = pos.peak * (1 + self.risk.trailing_stop_pct)
                if bar.high < level:
                    return 0.0
                return max(bar.open, level)
            level = pos.peak * (1 - self.risk.trailing_stop_pct)
            if bar.low > level:
                return 0.0
            return min(bar.open, level)
        return bar.close

    # ------------------------------------------------------------ 成交记录
    def _do_buy(self, portfolio: Portfolio, symbol: str, qty: float, price: float,
                reason: str, trades: list, names: dict, ts: int,
                strategy_key: str) -> None:
        fill = apply_slippage(price, "buy", self.fee_conf)
        amount = fill * qty
        fee = calc_fee(amount, "buy", self.fee_conf, "taker")
        if portfolio.buy(symbol, qty, fill, fee, names.get(symbol, ""), ts):
            trades.append({
                "ts": ts,
                "date": ts_to_str(ts),
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "side": "buy",
                "direction": "long",
                "qty": round(qty, 8),
                "price": round(fill, 6),
                "amount": round(amount, 2),
                "fee": round(fee, 4),
                "pnl": 0.0,
                "reason": reason,
                "strategy": strategy_key,
            })

    def _do_sell(self, portfolio: Portfolio, symbol: str, qty: float, price: float,
                 reason: str, trades: list, names: dict, ts: int) -> None:
        pos = portfolio.position(symbol)
        if not pos:
            return
        avg_cost = pos.avg_cost
        fill = apply_slippage(price, "sell", self.fee_conf)
        amount = fill * qty
        fee = calc_fee(amount, "sell", self.fee_conf, "taker")
        pnl = round((fill - avg_cost) * qty - fee, 2)
        if portfolio.sell(symbol, qty, fill, fee):
            trades.append({
                "ts": ts,
                "date": ts_to_str(ts),
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "side": "sell",
                "direction": "long",
                "qty": round(qty, 8),
                "price": round(fill, 6),
                "amount": round(amount, 2),
                "fee": round(fee, 4),
                "pnl": pnl,
                "reason": reason,
                "strategy": "",
            })

    def _do_short(self, portfolio: Portfolio, symbol: str, qty: float, price: float,
                  reason: str, trades: list, names: dict, ts: int,
                  strategy_key: str) -> None:
        """开空成交记录。"""
        fill = apply_slippage(price, "sell", self.fee_conf)
        amount = fill * qty
        fee = calc_fee(amount, "sell", self.fee_conf, "taker")
        if portfolio.open_short(symbol, qty, fill, fee, names.get(symbol, ""), ts):
            trades.append({
                "ts": ts,
                "date": ts_to_str(ts),
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "side": "short",
                "direction": "short",
                "qty": round(qty, 8),
                "price": round(fill, 6),
                "amount": round(amount, 2),
                "fee": round(fee, 4),
                "pnl": 0.0,
                "reason": reason,
                "strategy": strategy_key,
            })

    def _do_cover(self, portfolio: Portfolio, symbol: str, qty: float, price: float,
                  reason: str, trades: list, names: dict, ts: int) -> None:
        """平空成交记录（买回）。"""
        pos = portfolio.position(symbol)
        if not pos or pos.qty >= -1e-12:
            return
        avg_cost = pos.avg_cost
        fill = apply_slippage(price, "buy", self.fee_conf)
        amount = fill * qty
        fee = calc_fee(amount, "buy", self.fee_conf, "taker")
        pnl = round((avg_cost - fill) * qty - fee, 2)
        if portfolio.cover(symbol, qty, fill, fee):
            trades.append({
                "ts": ts,
                "date": ts_to_str(ts),
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "side": "cover",
                "direction": "short",
                "qty": round(qty, 8),
                "price": round(fill, 6),
                "amount": round(amount, 2),
                "fee": round(fee, 4),
                "pnl": pnl,
                "reason": reason,
                "strategy": "",
            })

    # ------------------------------------------------------------ 基准
    def _benchmark(self, bars_map: dict, index_of: dict, all_ts: list[int],
                   capital: float) -> list[dict]:
        """等权持有基准：每根 K 线取所有标的涨跌幅的平均，累乘成净值。

        这是「什么都不做，把钱平均买一遍」的收益。
        策略跑不赢它，说明这段时间不如躺着 —— 这个对比比单看收益率有用得多。
        """
        curve: list[dict] = []
        nav = 1.0
        prev_close: dict[str, float] = {}
        for ts in all_ts:
            changes = []
            for sym, bars in bars_map.items():
                idx = index_of[sym].get(ts)
                if idx is None:
                    continue
                close = bars[idx].close
                prev = prev_close.get(sym)
                if prev and prev > 0:
                    changes.append(close / prev - 1)
                prev_close[sym] = close
            if changes:
                nav *= 1 + sum(changes) / len(changes)
            curve.append({"ts": ts, "date": ts_to_str(ts),
                          "total": round(capital * nav, 2)})
        return curve

    # ------------------------------------------------------------ 空结果
    def _empty_result(self, capital: float, message: str, leverage: float = 1.0) -> dict:
        return {
            "ok": False,
            "message": message,
            "metrics": compute_metrics([], [], capital, self.periods_per_year),
            "equity_curve": [],
            "benchmark_curve": [],
            "trades": [],
            "trade_total": 0,
            "final": Portfolio(capital, leverage=leverage).snapshot(),
            "bars_used": 0,
            "symbols": [],
            "names": {},
            "halted_days": 0,
            "leverage": leverage,
            "liquidations": 0,
        }


def run_backtest(strategy: Strategy, bars_map: dict[str, list[Bar]],
                 capital: float, risk_conf: dict | None = None,
                 fee_conf: dict | None = None,
                 names: dict[str, str] | None = None,
                 periods_per_year: int = 8760,
                 leverage: float = 1.0,
                 leverage_conf: dict | None = None) -> dict:
    """便捷函数，供接口层直接调用。"""
    engine = BacktestEngine(risk_conf, fee_conf, periods_per_year, leverage_conf)
    return engine.run(strategy, bars_map, capital, names, leverage=leverage)
