"""模拟实盘引擎：把行情、策略、风控、撮合串成一条流水线。

两种运行模式：
    auto（全自动）  系统扫描整个币池，按信号强度排序，自己挑最好的买，
                    自己下单，全程不需要人干预。
    semi（半自动）  只盯用户手选的币种。策略发现机会后不直接下单，
                    而是生成一张「待确认」单，等用户在前端点确认才执行。

和回测的关系
------------
同一套策略、同一套风控、同一套账本，区别只在「成交怎么来」：
回测按 K 线推算，这里真的把委托送进撮合通道（本地订单簿或币交所），
拿回执入账。所以这里跑出来的结果，比回测更接近真实 ——
它会告诉你「这单到底成不成、成了多少、滑了多少」。

挂单对账
--------
限价单很可能只成交一部分，剩下的挂在簿子里。引擎每隔几秒对一次账，
把「新成交的数量」补进账本（用 booked_qty 记录已入账数量，避免重复记账）。
这是「交易验证」最关键的一环：账面持仓必须和通道侧成交一致。

线程模型：后台一个守护线程按 tick_interval 循环，主线程（HTTP 服务）
随时可以读取 state() 或调用 confirm()/reject()。所有共享状态用 RLock 保护。
"""
from __future__ import annotations

import threading
import time

from .. import config as cfg_mod
from ..brokers.base import BrokerAdapter, BrokerError
from ..core.marketclock import MarketClock
from ..core.models import Bar, Order, Quote, Signal
from ..core.portfolio import Portfolio
from ..data.base import DataSource
from ..strategies.base import Strategy, classify_signal
from ..utils import RingLog, floor_step, fmt_price, fmt_qty, now_ts, safe_float
from . import state_store
from .metrics import compute_metrics
from .risk import RiskManager

# 同一币种的信号在这个时间窗内只处理一次，避免每轮都重复下单/刷屏
SIGNAL_COOLDOWN = 300
# 通道侧挂单多久对账一次（秒，按市场时间算）
RECONCILE_INTERVAL = 3
# 主动成交时给限价留的容忍度（基点）。
# 策略说「买」，就应该真的买到，而不是挂在下方便宜价等一整天。
# 所以下单价取对手价再让 25 个基点，既能立刻成交，又能防住极端滑点。
AGGRESSIVE_BPS = 25
# 每跑多少个 tick 落一次盘。按默认 3 秒一个 tick，约半分钟一次。
# 只在「正常停止」时落盘是不够的：关窗口、任务管理器结束进程都不会走 stop()，
# 那一次交易就白做了 —— 所以运行中也要定期存档。
SAVE_EVERY_TICKS = 10


class LiveEngine:
    def __init__(self, cfg: dict, source: DataSource, broker: BrokerAdapter,
                 strategy: Strategy, symbols: list[str],
                 mode: str = "auto", capital: float | None = None,
                 periods_per_year: int = 8760,
                 leverage: float | None = None):
        self.cfg = cfg or {}
        self.source = source
        self.broker = broker
        self.strategy = strategy
        self.symbols = list(symbols or [])
        self.mode = mode if mode in ("auto", "semi") else "auto"
        self.periods_per_year = max(1, int(periods_per_year))
        self.leverage_conf = cfg_mod.leverage_conf(self.cfg)

        eng_conf = self.cfg.get("engine", {}) or {}
        self.tick_interval = max(1.0, safe_float(eng_conf.get("tick_interval"), 3.0))
        self.warmup_bars = max(30, int(safe_float(eng_conf.get("warmup_bars"), 120)))
        max_logs = int(safe_float(eng_conf.get("max_logs"), 300))

        # 时间基准：优先用交易所提供的市场时间（SimMarket 调试台可以加速它）
        provider = getattr(source, "clock", None)
        self.clock = MarketClock(
            provider if callable(provider) else None,
            ttl=safe_float(eng_conf.get("clock_ttl"), 3.0),
            enabled=bool(eng_conf.get("clock_sync", True)),
        )
        self.clock.refresh(force=True)
        self.reconcile_enabled = bool(eng_conf.get("reconcile_orders", True))
        self._last_reconcile = 0.0

        init_capital = safe_float(capital, safe_float(self.cfg.get("capital"), 100_000.0))
        if leverage is None:
            init_leverage = self.leverage_conf["default"]
        else:
            init_leverage = max(1.0, min(self.leverage_conf["max"], safe_float(leverage, 1.0)))
        self.portfolio = Portfolio(init_capital, leverage=init_leverage)
        self.risk = RiskManager(self.cfg.get("risk", {}) or {})

        self.logs = RingLog(max_logs)
        self.quotes: dict[str, Quote] = {}
        self.names: dict[str, str] = {}

        self.pending: list[Order] = []        # 半自动待确认
        self.open_orders: list[Order] = []    # 已报出、还没完全成交
        self.orders: list[Order] = []         # 已结束委托（最近 200 条）
        self.recent_signals: list[dict] = []  # 最近信号，含被风控拦下的
        self.equity: list[dict] = []
        self.trade_log: list[dict] = []       # 成交明细（用于绩效统计）
        self._scan: list[dict] = []

        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_flag = threading.Event()
        self.running = False
        self.paused = False
        self.started_at = 0
        self.last_tick = 0
        self.tick_count = 0
        self.day_start_asset = init_capital
        self.trading_day = self.clock.day()
        self.halted_today = False

        self._order_seq = 0
        self._signal_cooldown: dict[str, float] = {}
        self._bars_cache: dict[str, tuple[float, list[Bar]]] = {}
        self._last_error = ""
        self._ticks_since_save = 0

        # 接入币交所时的账户对账（见 sync_account）
        self.exchange_account: dict | None = None
        self.account_source = "local"
        self._account_synced_at = 0.0
        self._account_sync_failed = 0
        self._sync_lock = threading.Lock()

        # 最后一步：把上次的账户接上（见 _restore_state 的说明）
        self.restored = self._restore_state(capital, leverage)
        # 纸面通道按虚拟时间计息的基准时刻（接币交所时由交易所自己计息）
        self._last_interest_ts = self.clock.now()

    # ================================================================ 生命周期
    def start(self) -> None:
        # 接入币交所时，先把真实账户拉回来再开始。
        # 否则第一屏显示的是配置里的初始资金，跟控制台差一大截，
        # 用户第一眼就以为「钱不对」。
        self.sync_account(max_age=0)
        with self._lock:
            if self.running:
                return
            self._stop_flag.clear()
            self.running = True
            self.paused = False
            self.clock.refresh(force=True)
            self.started_at = self.clock.now()
            today = self.clock.day()
            # 同一天重启时，当日起始资产要沿用存档里的值，
            # 否则「当日盈亏」会被重启这一刻抹成 0（看着像今天没赚没亏）。
            if not (self.restored and self.trading_day == today):
                self.day_start_asset = self.portfolio.total_asset
                self.trading_day = today

        clock_status = self.clock.status()
        self.logs.info(
            f"引擎启动｜模式：{'全自动' if self.mode == 'auto' else '半自动'}"
            f"｜策略：{self.strategy.name}｜标的 {len(self.symbols)} 个"
            f"｜时间基准：{'交易所时间' if clock_status.get('source') == 'market' else '本机时间'}"
        )
        if clock_status.get("accelerated"):
            self.logs.warn(
                f"检测到市场时间已加速：{clock_status.get('speed_label')}"
                f"（虚拟时间 {clock_status.get('virtual_time')}），"
                f"跨日与当日盈亏会按交易所时间计算"
            )
        if self.account_source == "exchange":
            view = self.account_view()
            self.logs.info(
                f"账户以币交所为准：总资产 {view['total_asset']:,.2f} USDT"
                f"（可用 {view['cash']:,.2f} / 冻结 {view.get('frozen_cash', 0):,.2f}"
                f" / 持仓 {view['market_value']:,.2f}），与控制台同一数据源")
        if self.portfolio.leverage > 1.0:
            self.logs.info(
                f"杠杆 {self.portfolio.leverage:g}x 已生效：可开名义仓位约为可用现金的 "
                f"{self.portfolio.leverage:g} 倍，借款按日计息 "
                f"{self.leverage_conf['borrow_rate_daily']*100:.3f}%/天，"
                f"权益/持仓市值低于 {self.leverage_conf['maintenance_ratio']*100:.1f}% 时强平")

        self._thread = threading.Thread(target=self._loop, name="quantcrypto-live",
                                        daemon=True)
        self._thread.start()

    def stop(self, reason: str = "手动停止") -> None:
        stale: list[Order] = []
        with self._lock:
            if not self.running:
                return
            self.running = False
            self.paused = False
            self._stop_flag.set()
            # 停止后待确认单自动失效，避免下次打开界面还看到过期的委托
            stale = list(self.pending)
            self.pending.clear()
            for order in stale:
                order.status = "cancelled"
                order.reason = f"{order.reason}｜引擎停止，委托作废"
                order.updated_at = self.clock.now()
                self.orders.append(order)
            if len(self.orders) > 200:
                self.orders = self.orders[-200:]
        self.logs.info(f"引擎已停止（{reason}）" + (
            f"，{len(stale)} 张待确认单已作废" if stale else ""))
        self._save_state()

    def pause(self) -> None:
        with self._lock:
            self.paused = True
        self.logs.warn("已暂停：停止产生新信号，已有持仓继续按止损止盈监控")

    def resume(self) -> None:
        with self._lock:
            self.paused = False
        self.logs.info("已恢复运行")

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ================================================================ 主循环
    def _loop(self) -> None:
        while not self._stop_flag.is_set():
            try:
                self._tick()
            except Exception as exc:  # 任何异常都不能让线程死掉
                self._last_error = str(exc)
                self.logs.error(f"本轮执行出错：{exc}")
            # 分段等待，保证 stop() 能及时生效
            waited = 0.0
            while waited < self.tick_interval and not self._stop_flag.is_set():
                time.sleep(0.2)
                waited += 0.2

    def _tick(self) -> None:
        # ---------- 0. 校准交易所时间（加速后每轮都可能跨日） ----------
        self.clock.refresh()

        # ---------- 1. 取行情 ----------
        symbols = self.symbols or None
        quotes = self.source.get_quotes(symbols)
        if not quotes:
            if self.tick_count % 10 == 0:
                self.logs.warn("本轮没有取到行情，检查数据源连接")
            self.tick_count += 1
            return

        with self._lock:
            self.quotes = quotes
            for symbol, quote in quotes.items():
                if quote.name:
                    self.names[symbol] = quote.name
            if not self.symbols:
                self.symbols = sorted(quotes.keys())
            self.portfolio.update_prices({s: q.last for s, q in quotes.items()})
            self.tick_count += 1
            self.last_tick = self.clock.now()

        # 账户对账：接入币交所时，本地账本必须跟着交易所走，
        # 否则「这里显示的总资产」和「控制台显示的」永远是两个数。
        # 必须排在「记净值点 / 跨日 / 风控」之前 ——
        # 那三件事都要用真实的现金和持仓。
        self.sync_account()

        # 纸面通道：按虚拟时间对杠杆负债计息（接币交所时由交易所计息再同步回来）
        if not self.supports_account_sync():
            with self._lock:
                now = self.clock.now()
                elapsed = now - self._last_interest_ts
                if elapsed > 0:
                    self.portfolio.accrue_interest(
                        elapsed, self.leverage_conf["borrow_rate_daily"])
                    self._last_interest_ts = now

        with self._lock:
            self._roll_day_if_needed()
            self._record_equity()

        # 定期存档（放在锁外：写文件不该占着账本的锁）
        self._maybe_save()

        # ---------- 1.5 推进挂单 + 对账 ----------
        try:
            self.broker.sync_market(quotes)
        except Exception as exc:
            self.logs.warn(f"撮合推进异常：{exc}")
        self._reconcile_orders()

        if self.paused:
            return

        # ---------- 1.9 维持保证金检查（纸面通道；币交所那边自己会强平） ----------
        if not self.supports_account_sync() and self.portfolio.is_liquidatable(
                self.leverage_conf["maintenance_ratio"]):
            self.logs.warn(
                f"账户权益 {self.portfolio.total_asset:,.2f} 已跌破维持保证金线"
                f"（持仓市值 {self.portfolio.market_value:,.2f} × "
                f"{self.leverage_conf['maintenance_ratio']*100:.1f}%），强制平仓")
            for symbol in list(self.portfolio.positions.keys()):
                pos = self.portfolio.position(symbol)
                quote = self.quotes.get(symbol)
                if not pos or abs(pos.qty) <= 1e-12 or not quote or quote.last <= 0:
                    continue
                if pos.qty > 0:
                    self._dispatch(symbol=symbol, side="sell", qty=pos.qty,
                                   price=quote.last, reason="保证金不足，强制平仓",
                                   source="risk", direction="long")
                else:
                    self._dispatch(symbol=symbol, side="buy", qty=abs(pos.qty),
                                   price=quote.last, reason="保证金不足，强制平仓",
                                   source="risk", direction="short")
            self.halted_today = True

        # ---------- 2. 强制止损 / 止盈（多空通用） ----------
        for trig in self.risk.check_stops(self.portfolio):
            quote = self.quotes.get(trig["symbol"])
            price = safe_float(quote.last) if quote else 0.0
            if price <= 0 or trig["qty"] <= 0:
                continue
            if trig.get("direction") == "short":
                self._dispatch(
                    symbol=trig["symbol"], side="buy", qty=trig["qty"], price=price,
                    reason=trig["reason"], source="risk", direction="short",
                )
            else:
                self._dispatch(
                    symbol=trig["symbol"], side="sell", qty=trig["qty"], price=price,
                    reason=trig["reason"], source="risk", direction="long",
                )

        # ---------- 3. 当日亏损熔断 ----------
        if self.risk.daily_loss_breached(self.portfolio, self.day_start_asset):
            if not self.halted_today:
                self.halted_today = True
                self.logs.warn(
                    f"当日亏损超过 {self.risk.max_daily_loss_pct*100:.1f}%，"
                    f"今天不再开新仓（止损止盈仍然生效）"
                )
            return

        # ---------- 4. 策略信号 + 扫描面板 ----------
        buy_signals: list[Signal] = []
        sell_signals: list[Signal] = []
        short_signals: list[Signal] = []
        cover_signals: list[Signal] = []
        scan_rows: list[dict] = []

        for symbol in self.symbols:
            quote = self.quotes.get(symbol)
            if not quote or quote.last <= 0:
                continue
            bars = self._get_bars(symbol)
            pos = self.portfolio.position(symbol)
            pos_view = pos.to_view() if pos and abs(pos.qty) > 1e-12 else None

            row = {
                "symbol": symbol,
                "name": quote.name or self.names.get(symbol, symbol),
                "price": round(quote.last, 6),
                "change_pct": round(quote.change_pct * 100, 2),
                "held": bool(pos_view),
                "state": "—",
                "detail": "K 线不足，暂不评估",
                "tags": [],
            }

            if len(bars) < self.strategy.warmup:
                scan_rows.append(row)
                continue

            last_index = len(bars) - 1
            try:
                sig = self.strategy.evaluate(symbol, bars, pos_view, index=last_index)
                info = self.strategy.inspect(symbol, bars, pos_view, index=last_index)
            except Exception as exc:
                self.logs.warn(f"{symbol} 策略计算异常：{exc}")
                scan_rows.append(row)
                continue

            if info:
                row.update({
                    "state": info.get("state", "—"),
                    "detail": info.get("detail", ""),
                    "tags": info.get("tags", []),
                })
            scan_rows.append(row)

            if not sig:
                continue
            action = classify_signal(sig, pos_view)
            if action == "sell":
                sell_signals.append(sig)
            elif action == "cover":
                cover_signals.append(sig)
            elif action == "buy":
                buy_signals.append(sig)
            elif action == "short":
                short_signals.append(sig)

        with self._lock:
            self._scan = scan_rows

        # ---------- 5. 先平仓（平多/平空），再开新仓（开多/开空） ----------
        for sig in sell_signals:
            if self._on_cooldown(sig.symbol):
                continue
            qty = self.risk.plan_sell(self.portfolio, sig.symbol, 1.0)
            if qty <= 0:
                continue
            self._dispatch(sig.symbol, "sell", qty, sig.price, sig.reason,
                           source="signal", direction="long")
            self._mark_cooldown(sig.symbol)

        for sig in cover_signals:
            if self._on_cooldown(sig.symbol):
                continue
            qty = self.risk.plan_cover(self.portfolio, sig.symbol, 1.0)
            if qty <= 0:
                continue
            self._dispatch(sig.symbol, "buy", qty, sig.price, sig.reason,
                           source="signal", direction="short")
            self._mark_cooldown(sig.symbol)

        for sig in self.risk.rank_buys(buy_signals):
            if self._on_cooldown(sig.symbol):
                continue
            qty, note = self.risk.plan_buy(self.portfolio, sig, sig.price)
            if qty <= 0:
                self._record_signal(sig, "blocked", note)
                self._mark_cooldown(sig.symbol)
                continue
            self._dispatch(sig.symbol, "buy", qty, sig.price, sig.reason,
                           source="signal", direction="long")
            self._mark_cooldown(sig.symbol)

        for sig in self.risk.rank_shorts(short_signals):
            if self._on_cooldown(sig.symbol):
                continue
            qty, note = self.risk.plan_short(self.portfolio, sig, sig.price)
            if qty <= 0:
                self._record_signal(sig, "blocked", note)
                self._mark_cooldown(sig.symbol)
                continue
            self._dispatch(sig.symbol, "sell", qty, sig.price, sig.reason,
                           source="signal", direction="short")
            self._mark_cooldown(sig.symbol)

    # ================================================================ 下单
    def _aggressive_price(self, symbol: str, side: str, fallback: float) -> float:
        """按对手价 + 容忍度算出「能立刻成交」的限价。

        为什么不用市价单：市价单在深度差的时候会吃穿好几档，滑点不可控。
        用「对手价 ± 25bp」的保护限价，既能成交，又给滑点设了上限。
        """
        quote = self.quotes.get(symbol)
        base = 0.0
        if quote:
            base = safe_float(quote.ask) if side == "buy" else safe_float(quote.bid)
            if base <= 0:
                base = safe_float(quote.last)
        if base <= 0:
            base = safe_float(fallback)
        if base <= 0:
            return 0.0
        factor = 1 + AGGRESSIVE_BPS / 10000.0 if side == "buy" \
            else 1 - AGGRESSIVE_BPS / 10000.0
        return round(base * factor, 8)

    def _dispatch(self, symbol: str, side: str, qty: float, price: float,
                  reason: str, source: str, direction: str = "long") -> None:
        """统一出口：全自动直接下单，半自动生成待确认单。"""
        order = self._make_order(symbol, side, qty,
                                 self._aggressive_price(symbol, side, price),
                                 reason, source, direction)

        if self.mode == "semi" and source not in ("risk", "manual"):
            # 半自动：策略信号需要人工确认；风控止损不等人，直接执行
            with self._lock:
                if self._has_pending(symbol, side, direction):
                    return
                self.pending.append(order)
            self.logs.warn(
                f"待确认：{side_text(side, direction)} {self._label(symbol)} {fmt_qty(qty)} 个 "
                f"@ {fmt_price(order.price)}｜{reason}",
                order_id=order.id,
            )
            return

        self._cancel_superseded(order)
        self._execute(order)

    def _cancel_superseded(self, order: Order) -> None:
        """新委托下达前，先撤掉同币种、同买卖侧、同方向的旧挂单。

        典型场景：上一张平仓限价单没成交还挂着，策略/止损又发来新的平仓信号。
        交易所会把被旧挂单冻结的持仓/资金算作「不可用」，不撤旧单，新单就会
        被拒（可平数量不足 / 可用持仓不足），止损也就跟着失效。
        新意图取代旧意图：先撤后下；撤不掉（可能刚好成交）就交给挂单对账处理。
        """
        direction = order.direction or "long"
        with self._lock:
            stale = [o for o in self.open_orders
                     if o.symbol == order.symbol and o.side == order.side
                     and (o.direction or "long") == direction]
        for old in stale:
            try:
                self.broker.cancel_order(old.broker_order_id)
            except BrokerError as exc:
                self.logs.warn(
                    f"旧挂单 #{old.id} 撤销失败（{self._label(old.symbol)}）：{exc.message}")
                continue
            except Exception as exc:
                self.logs.warn(
                    f"旧挂单 #{old.id} 撤销异常（{self._label(old.symbol)}）：{exc}")
                continue
            old.status = "cancelled"
            old.reason = f"{old.reason}｜被新委托取代"
            old.updated_at = self.clock.now()
            with self._lock:
                if old in self.open_orders:
                    self.open_orders.remove(old)
            self._push_order(old)
            self.logs.info(
                f"已撤旧挂单 #{old.id}（{self._label(old.symbol)}），由新委托取代")

    def _execute(self, order: Order) -> None:
        """真正把单送进通道，并按回执更新账本。"""
        try:
            receipt = self.broker.place_order(
                order.symbol, order.side, order.qty, order.price, order.order_type,
                direction=order.direction)
        except BrokerError as exc:
            order.status = "rejected"
            order.reason = f"{order.reason}｜下单失败：{exc.message}"
            order.updated_at = self.clock.now()
            self._push_order(order)
            self.logs.error(f"下单失败 {self._label(order.symbol)}：{exc.message}")
            return
        except Exception as exc:
            order.status = "rejected"
            order.reason = f"{order.reason}｜异常：{exc}"
            order.updated_at = self.clock.now()
            self._push_order(order)
            self.logs.error(f"下单异常 {self._label(order.symbol)}：{exc}")
            return

        order.broker_order_id = str(receipt.get("broker_order_id", ""))
        order.updated_at = self.clock.now()
        self._apply_receipt(order, receipt)

        if order.status in ("submitted", "partial"):
            with self._lock:
                self.open_orders.append(order)
            self.logs.info(
                f"已报未成交 {self._label(order.symbol)} {fmt_qty(order.qty)} 个 "
                f"@ {fmt_price(order.price)}（已成交 {fmt_qty(order.filled_qty)}）",
                order_id=order.id,
            )
        else:
            self._push_order(order)

    def _apply_receipt(self, order: Order, receipt: dict) -> None:
        """按回执的「累计值」计算增量并入账。

        为什么用增量：同一张委托可能被撮合好几次（部分成交）。
        回执给的是累计成交量和累计手续费，如果每次都对全量入账，
        账上会凭空多出几倍的仓位和手续费。
        """
        status = str(receipt.get("status") or "submitted")
        cum_qty = safe_float(receipt.get("filled_qty"))
        cum_amount = safe_float(receipt.get("filled_amount"))
        cum_fee = safe_float(receipt.get("fee"))

        delta_qty = round(cum_qty - order.booked_qty, 10)
        delta_amount = round(cum_amount - order.filled_amount, 6)
        delta_fee = round(cum_fee - order.fee, 10)

        if delta_qty > 1e-10:
            price = delta_amount / delta_qty
            if price <= 0:
                price = safe_float(receipt.get("price")) or order.price
            self._book_fill(order, delta_qty, price, max(0.0, delta_fee))
            order.booked_qty = round(cum_qty, 10)

        order.filled_qty = round(cum_qty, 10)
        order.filled_amount = round(cum_amount, 6)
        order.fee = round(cum_fee, 10)
        order.filled_price = round(cum_amount / cum_qty, 8) if cum_qty > 0 else 0.0
        if receipt.get("reason"):
            order.reason = f"{order.reason}｜{receipt['reason']}" \
                if receipt["reason"] not in order.reason else order.reason

        if status == "filled":
            order.status = "filled"
        elif status in ("cancelled", "rejected"):
            order.status = status
            if status == "cancelled" and order.filled_qty > 0:
                order.reason = f"{order.reason}｜部分成交后撤销"
        elif status == "partial":
            order.status = "partial"
        else:
            order.status = "submitted"

    def _book_fill(self, order: Order, qty: float, price: float, fee: float) -> bool:
        """把一笔成交记进本地账本。回测、模拟、实盘共用同一套 Portfolio。

        接入币交所时这里有个坑，必须区分处理：
        交易所是「成交即改余额」，回执到手时它那边已经扣过钱、加过仓了。
        如果本地再调一次 portfolio.buy()，等于同一笔钱扣两遍
        （哪怕下一轮对账会纠正，中间那几秒的持仓和现金都是错的）。
        所以外部通道只记成交明细，余额与持仓交给 sync_account 对齐。
        """
        avg_before = 0.0
        pos = self.portfolio.position(order.symbol)
        if pos:
            avg_before = pos.avg_cost

        external = self.supports_account_sync()
        direction = order.direction or "long"
        with self._lock:
            if external:
                # 账由交易所记；这里只补本地统计口径
                ok = True
                if order.side == "sell" and direction == "long":
                    pnl = (price - avg_before) * qty - fee
                elif order.side == "buy" and direction == "short":
                    pnl = (avg_before - price) * qty - fee
                else:
                    pnl = 0.0
                self.portfolio.trade_count += 1
                self.portfolio.fill_count += 1
            elif direction == "long" and order.side == "buy":
                ok = self.portfolio.buy(order.symbol, qty, price, fee,
                                        self.names.get(order.symbol, ""), self.clock.now())
                pnl = 0.0
            elif direction == "long" and order.side == "sell":
                ok = self.portfolio.sell(order.symbol, qty, price, fee)
                pnl = (price - avg_before) * qty - fee if ok else 0.0
            elif direction == "short" and order.side == "sell":
                ok = self.portfolio.open_short(order.symbol, qty, price, fee,
                                               self.names.get(order.symbol, ""),
                                               self.clock.now())
                pnl = 0.0
            else:  # short + buy：平空
                ok = self.portfolio.cover(order.symbol, qty, price, fee)
                pnl = (avg_before - price) * qty - fee if ok else 0.0

        if ok:
            self.trade_log.append({
                "ts": self.clock.now(),
                "symbol": order.symbol,
                "side": order.side,
                "direction": direction,
                "qty": round(qty, 8),
                "price": round(price, 6),
                "amount": round(price * qty, 2),
                "fee": round(fee, 4),
                "pnl": round(pnl, 2),
            })
            if len(self.trade_log) > 2000:
                self.trade_log = self.trade_log[-2000:]
            self.logs.trade(
                f"{side_text(order.side, direction)}成交 {self._label(order.symbol)} "
                f"{fmt_qty(qty)} 个 @ {fmt_price(price)}，费用 {fee:.4f}｜{order.reason}",
                order_id=order.id,
            )
            # 外部通道：成交后立刻拉一次真实账户，界面上的持仓/余额马上是对的，
            # 不用等下一个 tick
            if external:
                self.sync_account(max_age=0)
            # 每笔成交立刻存档：成交是账本唯一真正变化的地方，最值得保住
            self._save_state()
        else:
            self.logs.error(f"账本更新失败：{side_text(order.side, direction)} "
                            f"{self._label(order.symbol)} {fmt_qty(qty)} 个（资金或持仓不足）")
        return ok

    def _reconcile_orders(self) -> None:
        """挂单对账：把通道侧「已报未成交」的委托同步回本地账本。

        纸面通道在本地撮合，挂单状态直接从内存读；
        币交所通道要问一次接口。两者都走 list_orders()，逻辑统一。
        """
        if not self.reconcile_enabled:
            return
        with self._lock:
            watch = list(self.open_orders)
        if not watch:
            return

        now = self.clock.now()
        if now - self._last_reconcile < RECONCILE_INTERVAL:
            return
        self._last_reconcile = now

        try:
            remote_list = self.broker.list_orders(limit=60)
        except BrokerError as exc:
            self.logs.warn(f"挂单对账失败：{exc.message}")
            return
        except Exception as exc:      # 对账失败不能影响主流程
            self.logs.warn(f"挂单对账异常：{exc}")
            return

        remote = {str(r.get("id")): r for r in remote_list if isinstance(r, dict)}

        for order in list(watch):
            row = remote.get(str(order.broker_order_id))
            if row:
                self._apply_receipt(order, {
                    "status": row.get("status", order.status),
                    "filled_qty": row.get("filled_qty", 0),
                    "filled_amount": row.get("filled_amount", 0),
                    "fee": row.get("fee", 0),
                    "price": row.get("avg_fill_price", 0),
                    "reason": row.get("reject_reason", ""),
                })
            # 通道侧查不到这张单时不在这里判超时：
            # 挂单存活时间由通道按「真实秒」自己管（纸面通道的 order_ttl_sec），
            # 引擎若按市场时间判超时，在 600 倍速回放里 30 分钟会变成 3 秒，
            # 刚挂上的单子立刻被误撤 —— 这个坑踩过一次就够了。

            if order.status not in ("submitted", "partial"):
                with self._lock:
                    if order in self.open_orders:
                        self.open_orders.remove(order)
                self._push_order(order)
                if order.status == "filled":
                    self.logs.trade(
                        f"委托全部成交 {self._label(order.symbol)} "
                        f"{fmt_qty(order.filled_qty)} 个，均价 {fmt_price(order.filled_price)}",
                        order_id=order.id)
                elif order.status in ("cancelled", "rejected"):
                    self.logs.warn(
                        f"委托未全部成交 {self._label(order.symbol)}：{order.reason}")

    # ================================================================ 手动下单
    def place_manual(self, payload: dict) -> dict:
        """手动下一张单，用来验证撮合链路是否正常。

        这不是给策略用的，是给「我想亲手试一下这个价格能不能成交」用的。
        验证撮合是否可靠，最快的方法就是自己挂一张限价单看它怎么成交。
        """
        symbol = str(payload.get("symbol") or "").strip()
        side = str(payload.get("side") or "buy").lower()
        order_type = str(payload.get("type") or "limit").lower()
        raw_dir = str(payload.get("direction") or "").strip().lower()
        qty = floor_step(safe_float(payload.get("qty")), self.risk.qty_step)
        price = safe_float(payload.get("price"))

        if symbol not in self.quotes:
            raise ValueError(f"{symbol} 不在当前监控列表中")
        if side not in ("buy", "sell"):
            raise ValueError("买卖方向只能是 buy 或 sell")
        if raw_dir not in ("", "long", "short"):
            raise ValueError("交易方向只能是 long（做多）或 short（做空）")
        if order_type not in ("limit", "market"):
            raise ValueError("委托类型只能是 limit 或 market")
        if qty <= 0:
            raise ValueError(f"数量必须大于 0（最小步长 {self.risk.qty_step}）")
        if order_type == "limit" and price <= 0:
            raise ValueError("限价单必须填写价格")

        pos = self.portfolio.position(symbol)
        direction = raw_dir or ("short" if (pos and pos.qty < -1e-12) else "long")
        if direction == "long" and side == "buy" and pos and pos.qty < -1e-12:
            raise ValueError("当前持有空头仓位，请先平空再做多")
        if direction == "short" and side == "sell" and pos and pos.qty > 1e-12:
            raise ValueError("当前持有多头仓位，请先平多再做空")
        if direction == "long" and side == "sell":
            held = pos.qty if (pos and pos.qty > 0) else 0.0
            if qty > held + 1e-9:
                raise ValueError(f"持仓不足：当前持有多头 {held:g} 个")
        if direction == "short" and side == "buy":
            held = abs(pos.qty) if (pos and pos.qty < 0) else 0.0
            if qty > held + 1e-9:
                raise ValueError(f"可平空数量不足：当前持有空头 {held:g} 个")

        order = self._make_order(symbol, side, qty, price,
                                 "手动下单验证", "manual", direction)
        order.order_type = order_type
        self._cancel_superseded(order)
        self._execute(order)
        return {"ok": True, "order": order.to_dict()}

    # ================================================================ 半自动确认
    def confirm(self, order_id: int) -> dict:
        """用户确认一张待确认单。会按最新价重新校验资金与仓位。"""
        with self._lock:
            order = next((o for o in self.pending if o.id == int(order_id)), None)
            if not order:
                raise ValueError("该委托不存在或已被处理")
            self.pending.remove(order)
            quote = self.quotes.get(order.symbol)
            latest = safe_float(quote.last) if quote else 0.0

        def fail(message: str) -> dict:
            # 校验没通过时把单子放回待确认列表：用户还能稍后重试或手动忽略，
            # 而不是一点确认单子就凭空消失。
            with self._lock:
                if order not in self.pending:
                    self.pending.append(order)
            return {"ok": False, "message": message}

        if latest <= 0:
            self.logs.error(f"确认失败：{self._label(order.symbol)} 没有最新行情")
            return fail("没有最新行情，请稍后再试")

        # 价格变了，重新算能开/能平多少
        direction = order.direction or "long"
        if direction == "long" and order.side == "buy":
            fake_signal = Signal(symbol=order.symbol, action="buy",
                                 score=60, reason=order.reason)
            qty, note = self.risk.plan_buy(self.portfolio, fake_signal, latest)
            if qty <= 0:
                self.logs.warn(f"确认失败：{note}")
                return fail(note)
            order.qty = qty
        elif direction == "short" and order.side == "sell":
            fake_signal = Signal(symbol=order.symbol, action="short",
                                 score=60, reason=order.reason)
            qty, note = self.risk.plan_short(self.portfolio, fake_signal, latest)
            if qty <= 0:
                self.logs.warn(f"确认失败：{note}")
                return fail(note)
            order.qty = qty
        elif direction == "short" and order.side == "buy":
            qty = self.risk.plan_cover(self.portfolio, order.symbol, 1.0)
            if qty <= 0:
                return fail("没有可平仓的空头持仓")
            order.qty = qty
        order.price = self._aggressive_price(order.symbol, order.side, latest)

        self._cancel_superseded(order)
        self._execute(order)
        self.logs.info(f"已确认委托 #{order.id}")
        return {"ok": True, "order": order.to_dict()}

    def reject(self, order_id: int) -> dict:
        with self._lock:
            order = next((o for o in self.pending if o.id == int(order_id)), None)
            if not order:
                raise ValueError("该委托不存在或已被处理")
            self.pending.remove(order)
            order.status = "cancelled"
            order.reason = f"{order.reason}｜用户拒绝"
            order.updated_at = self.clock.now()
            self._push_order(order)
        self.logs.info(f"已拒绝委托 #{order.id}（{self._label(order.symbol)}）")
        return {"ok": True}

    def cancel(self, order_id: int) -> dict:
        """撤掉通道侧的挂单。"""
        with self._lock:
            order = next((o for o in self.open_orders if o.id == int(order_id)), None)
            if not order:
                order = next((o for o in self.orders if o.id == int(order_id)), None)
        if not order or not order.broker_order_id:
            raise ValueError("找不到可撤的委托")
        try:
            self.broker.cancel_order(order.broker_order_id)
        except BrokerError as exc:
            return {"ok": False, "message": exc.message}

        order.status = "cancelled"
        order.reason = f"{order.reason}｜用户撤单"
        order.updated_at = self.clock.now()
        with self._lock:
            if order in self.open_orders:
                self.open_orders.remove(order)
        self._push_order(order)
        self.logs.info(f"已撤单 #{order.id}（{self._label(order.symbol)}）")
        return {"ok": True}

    # ================================================================ 账户对账
    def supports_account_sync(self) -> bool:
        """这个通道的账户能不能从外部拉回来（纸面通道不能）。"""
        return bool(getattr(self.broker, "external", False)
                    and callable(getattr(self.broker, "get_account", None)))

    def sync_account(self, max_age: float = 1.0) -> bool:
        """从交易所拉一次账户，并让本地账本跟着它走。

        为什么必须这么做
        ----------------
        量化平台原来自己记一套账（Portfolio），从配置里的初始资金起算，
        只知道「本进程下过的单」。而控制台看的是交易所账户的账本 ——
        那个账户还经历过：上一次会话的持仓、别处下的单、管理员注资/重置。
        两套账各记各的，数字当然对不上，而且会越差越多。

        修法就是「账户以交易所为准」：
        每次拉 /api/account（控制台用户与资金读的也是这一个接口），
        用它覆盖本地账本。同一接口、同一公式、同一价格源，
        两边的总资产就没有第二种可能。

        max_age：缓存多久算新鲜。state() 每次轮询都要拿最新数，
        但 1.8 秒内重复调用不必重复请求。
        """
        if not self.supports_account_sync():
            return False

        now = time.time()
        if max_age > 0 and self.exchange_account is not None \
                and now - self._account_synced_at < max_age:
            return True

        # 引擎线程和 HTTP 线程可能同时来拉：谁抢到谁拉，另一个直接用上一份。
        # 用非阻塞锁而不是排队等 —— 页面刷新不该被一次网络请求卡住。
        if not self._sync_lock.acquire(blocking=False):
            return self.exchange_account is not None
        try:
            now = time.time()
            if max_age > 0 and self.exchange_account is not None \
                    and now - self._account_synced_at < max_age:
                return True
            try:
                account = self.broker.get_account()
            except Exception as exc:
                self._account_sync_failed += 1
                # 只在前几次和每 100 次提醒一次，避免行情断开时刷屏
                if self._account_sync_failed in (1, 10) \
                        or self._account_sync_failed % 100 == 0:
                    self.logs.warn(
                        f"账户对账失败（第 {self._account_sync_failed} 次）：{exc}")
                return False
            if not isinstance(account, dict) or account.get("cash") is None:
                return False

            with self._lock:
                self.portfolio.apply_account(account)
                self.exchange_account = account
                self.account_source = "exchange"
                self._account_synced_at = now
                if self._account_sync_failed:
                    self.logs.info("账户对账已恢复，数字继续以交易所为准")
                self._account_sync_failed = 0
            return True
        finally:
            self._sync_lock.release()

    def account_view(self) -> dict:
        """给界面看的账户：有交易所快照就直接用它，没有才用本地账本。

        为什么不自己拿本地账本再算一遍总资产：
        交易所的市值是「它自己的最新价 × 数量」并已按分取整，
        本地再算一次会因为价格时点、四舍五入差出几分钱 ——
        用户看到的就是「两个页面差 3 块钱」，照样算不一致。
        要一模一样，就用它给的数。
        """
        local = self.portfolio.snapshot()
        ext = self.exchange_account
        if not ext:
            return local
        view = dict(local)                 # 保留 trade_count / fill_count 等本地统计
        for key in ("cash", "frozen_cash", "market_value", "total_asset",
                    "initial_capital", "total_pnl", "total_pnl_pct",
                    "realized_pnl", "total_fee", "position_count", "positions",
                    "leverage", "debt", "total_interest", "margin_ratio",
                    "buying_power"):
            if key in ext:
                view[key] = ext[key]
        if ext.get("updated_at"):
            view["updated_at"] = ext["updated_at"]
        return view

    # ================================================================ 状态输出
    def state(self) -> dict:
        # 先保证账户数字是刚拉的：控制台每 2 秒刷一次，这边也每轮都刷
        self.sync_account(max_age=1.0)
        with self._lock:
            quotes = [
                {
                    **q.to_dict(),
                    "held": bool(self.portfolio.position(q.symbol)),
                }
                for q in sorted(self.quotes.values(), key=lambda x: x.symbol)
            ]
            account = self.account_view()
            pending = [o.to_dict() for o in self.pending]
            open_orders = [o.to_dict() for o in self.open_orders]
            orders = [o.to_dict() for o in reversed(self.orders[-60:])]
            equity = self._sampled_equity()
            day_pnl = account["total_asset"] - self.day_start_asset
            return {
                "running": self.running,
                "paused": self.paused,
                "mode": self.mode,
                "strategy": self.strategy.describe(),
                "symbols": self.symbols,
                "account": account,
                "quotes": quotes,
                "pending": pending,
                "open_orders": open_orders,
                "orders": orders,
                "equity": equity,
                "scan": self._scan,
                "signals": self.recent_signals[-40:],
                "logs": self.logs.all()[-80:],
                "trade_log": self.trade_log[-120:],
                "risk": self.risk.describe(),
                "performance": self._performance(),
                "data_source": {"name": self.source.name, "label": self.source.label},
                "broker": {"name": self.broker.name, "label": self.broker.label,
                           "external": self.broker.external},
                "started_at": self.started_at,
                "last_tick": self.last_tick,
                "tick_count": self.tick_count,
                "trading_day": self.trading_day,
                "market_clock": self.clock.status(),
                "day_start_asset": round(self.day_start_asset, 2),
                "day_pnl": round(day_pnl, 2),
                "day_pnl_pct": round(day_pnl / self.day_start_asset * 100, 2)
                if self.day_start_asset else 0.0,
                "halted_today": self.halted_today,
                "last_error": self._last_error,
                "restored": bool(self.restored),
                # 账户数字的来源：exchange = 直接读币交所（与控制台同源）
                #                    local    = 本地纸面账本
                "account_source": self.account_source,
                "account_synced_at": int(self._account_synced_at),
                "leverage_config": self.leverage_conf,
            }

    def _performance(self) -> dict:
        """实时绩效：和回测用同一套指标算法，口径完全一致。"""
        curve = self.equity
        if len(curve) < 2:
            return compute_metrics([], [], self.portfolio.initial_capital,
                                   self.periods_per_year)
        return compute_metrics(curve, self.trade_log, self.portfolio.initial_capital,
                               self.periods_per_year)

    def _sampled_equity(self) -> list[dict]:
        """净值点太多时做降采样，保证前端画图流畅。"""
        points = self.equity
        if len(points) <= 500:
            return points
        step = max(2, len(points) // 400)
        sampled = points[::step]
        if sampled[-1] is not points[-1]:
            sampled.append(points[-1])
        return sampled

    # ================================================================ 内部工具
    def _make_order(self, symbol: str, side: str, qty: float, price: float,
                    reason: str, source: str, direction: str = "long") -> Order:
        with self._lock:
            self._order_seq += 1
            seq = self._order_seq
        return Order(
            id=seq,
            symbol=symbol,
            name=self.names.get(symbol, ""),
            side=side,
            direction="short" if direction == "short" else "long",
            qty=round(float(qty), 8),
            price=round(float(price), 8),
            order_type="limit",
            status="pending" if self.mode == "semi" and source not in ("risk", "manual")
            else "submitted",
            reason=reason,
            source="semi" if self.mode == "semi" and source not in ("risk", "manual")
            else source,
            strategy=self.strategy.key,
            created_at=self.clock.now(),
            updated_at=self.clock.now(),
        )

    def _push_order(self, order: Order) -> None:
        with self._lock:
            if any(o.id == order.id for o in self.orders):
                return
            self.orders.append(order)
            if len(self.orders) > 200:
                self.orders = self.orders[-200:]

    def _has_pending(self, symbol: str, side: str, direction: str = "long") -> bool:
        return any(o.symbol == symbol and o.side == side
                   and (o.direction or "long") == direction for o in self.pending)

    def _label(self, symbol: str) -> str:
        name = self.names.get(symbol) or self.portfolio_name(symbol)
        return f"{name}({symbol})" if name and name != symbol else symbol

    def portfolio_name(self, symbol: str) -> str:
        pos = self.portfolio.position(symbol)
        return pos.name if pos else ""

    def invalidate_cache(self) -> None:
        """清掉 K 线缓存。时间跳转 / 行情快进之后立刻重取，别等 TTL 过期。"""
        with self._lock:
            self._bars_cache.clear()
        self.clock.refresh(force=True)

    def _get_bars(self, symbol: str) -> list[Bar]:
        """带短缓存的 K 线读取，避免每轮都打接口。"""
        ttl = max(1.5, self.tick_interval * 1.1)
        now = time.time()
        with self._lock:
            cached = self._bars_cache.get(symbol)
        if cached and now - cached[0] < ttl:
            return cached[1]
        try:
            bars = self.source.get_bars(symbol, limit=max(self.warmup_bars, 300))
        except Exception as exc:
            self.logs.warn(f"{symbol} 取 K 线失败：{exc}")
            return cached[1] if cached else []
        with self._lock:
            self._bars_cache[symbol] = (now, bars)
        return bars

    def _on_cooldown(self, symbol: str) -> bool:
        last = self._signal_cooldown.get(symbol, 0)
        return self.clock.now() - last < SIGNAL_COOLDOWN

    def _mark_cooldown(self, symbol: str) -> None:
        self._signal_cooldown[symbol] = self.clock.now()

    def _record_signal(self, sig: Signal, status: str, note: str = "") -> None:
        item = sig.to_dict()
        item["status"] = status
        item["note"] = note
        with self._lock:
            self.recent_signals.append(item)
            if len(self.recent_signals) > 100:
                self.recent_signals = self.recent_signals[-100:]
        if status == "blocked":
            self.logs.info(f"信号未执行 {self._label(sig.symbol)}：{note}")

    def _record_equity(self) -> None:
        total = self.portfolio.total_asset
        point = {
            "ts": self.clock.now(),
            "total": round(total, 2),
            "cash": round(self.portfolio.cash, 2),
            "market_value": round(self.portfolio.market_value, 2),
        }
        # 同一秒内不重复记点，避免曲线出现锯齿
        if self.equity and self.equity[-1]["ts"] == point["ts"]:
            self.equity[-1] = point
        else:
            self.equity.append(point)
        if len(self.equity) > 5000:
            self.equity = self.equity[-5000:]

    def _roll_day_if_needed(self) -> None:
        """跨日：重置当日起始资产与熔断状态。

        交易日取的是「交易所时间」（加速后可能几秒就跨一天），
        拿不到交易所时间时就是本机 UTC 日期，与接入前一致。
        """
        today = self.clock.day()
        if today != self.trading_day:
            self.trading_day = today
            self.day_start_asset = self.portfolio.total_asset
            self.halted_today = False
            self.logs.info(f"进入新的交易日 {today}，当日起始资产 "
                           f"{self.day_start_asset:,.2f} USDT")

    # ================================================================ 持久化
    def _restore_state(self, capital: float | None,
                       leverage: float | None = None) -> bool:
        """启动时把上次的账户接回来。返回 True 表示确实恢复了。

        为什么必须有这一步
        ------------------
        以前只有 _save_state() 写文件，没有任何地方读 —— 等于每天记完账
        就把账本扔了。重启一次，现金回到 10 万、持仓清零、净值曲线重来，
        用户看到的就是「钱被重置了」。

        三条保护
        --------
        1. 存档坏了 / 缺字段 → 不恢复，当新账户开（Portfolio.from_state 返回 None）
        2. 本金被改动 → 不恢复。用户把初始资金从 10 万改成 20 万，
           意思就是要重新开户，拿旧账套新户会算错收益率
        3. 只补「账」，不补「单」：持仓、现金、净值、成交明细恢复；
           未成交的挂单不恢复（通道侧的单子重启后已经不可控，
           强行接回来会出现「账上有单、交易所没单」的对不上）
        """
        loaded = state_store.load_account()
        if not loaded:
            return False
        saved, account = loaded

        saved_capital = safe_float(account.get("initial_capital"))
        if capital is not None and saved_capital > 0 \
                and abs(float(capital) - saved_capital) > 0.01:
            self.logs.info(
                f"初始资金已从 {saved_capital:,.2f} 改为 {float(capital):,.2f}，"
                f"按新账户开始，不再读取旧存档")
            return False

        portfolio = Portfolio.from_state(account)
        if portfolio is None:
            self.logs.warn("上次的账户存档不可用，本次按新账户开始")
            return False

        # 本次会话指定的杠杆：无负债时直接采用；有负债时只允许调高或维持，
        # 降杠杆必须保证权益仍够覆盖新杠杆的保证金，否则保留原杠杆并提示。
        if leverage is not None:
            want = max(1.0, min(self.leverage_conf["max"], float(leverage)))
            if portfolio.debt > 1e-9 and want < portfolio.leverage:
                mv = portfolio.market_value
                if mv > 0 and portfolio.total_asset < mv / want - 1e-6:
                    self.logs.warn(
                        f"当前负债 {portfolio.debt:,.2f} 下不能把杠杆从 "
                        f"{portfolio.leverage:g}x 降到 {want:g}x，本次沿用原杠杆；"
                        f"请先减仓或还款")
                else:
                    portfolio.leverage = want
            else:
                portfolio.leverage = want

        equity = [p for p in (saved.get("equity") or []) if isinstance(p, dict)]
        trades = [t for t in (saved.get("trade_log") or []) if isinstance(t, dict)]
        with self._lock:
            self.portfolio = portfolio
            self.equity = equity[-5000:]
            self.trade_log = trades[-2000:]
            self.day_start_asset = (safe_float(saved.get("day_start_asset"))
                                    or portfolio.total_asset)
            self.trading_day = str(saved.get("trading_day") or "") or self.trading_day
            self.halted_today = bool(saved.get("halted_today"))
            self._order_seq = int(safe_float(saved.get("order_seq")))
            self._ticks_since_save = 0

        self.logs.info(
            f"已恢复上次账户：现金 {portfolio.cash:,.2f} USDT，"
            f"持仓 {portfolio.position_count} 个，"
            f"总资产 {portfolio.total_asset:,.2f} USDT")
        return True

    def _maybe_save(self) -> None:
        """运行中定期落盘，别等 stop() —— 关窗口不会走 stop()。"""
        self._ticks_since_save += 1
        if self._ticks_since_save >= SAVE_EVERY_TICKS:
            self._save_state()

    def _save_state(self) -> None:
        """把账户、净值、成交明细落盘。失败不影响运行（state_store 内部吞异常）。"""
        self._ticks_since_save = 0
        with self._lock:
            payload = {
                "saved_at": now_ts(),
                "mode": self.mode,
                "strategy": self.strategy.key,
                "broker": getattr(self.broker, "name", ""),
                "account": self.portfolio.to_state(),
                "equity": self.equity[-1000:],
                "trade_log": self.trade_log[-500:],
                "day_start_asset": round(self.day_start_asset, 8),
                "trading_day": self.trading_day,
                "halted_today": self.halted_today,
                "order_seq": self._order_seq,
            }
        state_store.save(payload)


def side_text(side: str, direction: str = "long") -> str:
    if direction == "short":
        return "卖出开空" if side == "sell" else "买入平空"
    return "买入开多" if side == "buy" else "卖出平多"
