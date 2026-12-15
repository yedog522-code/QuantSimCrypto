"""应用核心：管理数据源、通道、引擎的生命周期，并对外提供统一业务方法。

这一层是「前端」与「外部程序」共同的入口。
如果你要写自己的程序来驱动这个量化系统，调这些方法（或对应的 HTTP 接口）
就够了，不需要碰引擎内部。
"""
from __future__ import annotations

import threading
import time

from .. import config as cfg_mod
from ..brokers import BrokerError, build_broker
from ..core.matching import MatchingEngine
from ..core.portfolio import Portfolio
from ..data import build_source
from ..engine.backtest import BacktestEngine
from ..engine.live import LiveEngine
from ..engine.metrics import compute_metrics
from ..engine.risk import RiskManager
from ..engine import state_store
from ..strategies import (RuleError, create_custom, delete_custom, get_strategy,
                          has_strategy, indicator_catalog, list_strategies,
                          load_custom, operator_catalog, update_custom)
from ..utils import HttpError, RingLog, now_ts, safe_float


class AppError(Exception):
    """业务错误，接口层会转成 JSON 返回给调用方。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class App:
    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or cfg_mod.load()
        self._lock = threading.RLock()
        self.logs = RingLog(200)

        self.source = None
        self.engine: LiveEngine | None = None
        self.last_backtest: dict | None = None
        self.last_error = ""

        self._init_source()

    # ================================================================ 初始化
    def _init_source(self) -> None:
        try:
            self.source = build_source(self.cfg)
            self.source.connect()
            self.logs.info(f"行情源就绪：{self.source.label}")
        except Exception as exc:
            message = getattr(exc, "message", str(exc))
            self.logs.warn(f"行情源连接失败：{message}")
            # 连接失败也要能起服务，用户可以在界面上切换数据源
            self.source = build_source({"data": {"source": "mock"}})

    def reload_source(self, kind: str | None = None) -> dict:
        """切换/重载行情源。"""
        with self._lock:
            if kind:
                self.cfg.setdefault("data", {})["source"] = kind
                cfg_mod.save(self.cfg)
            if self.engine and self.engine.running:
                raise AppError("engine_running", "请先停止运行中的引擎，再切换数据源")
            old = self.source
            try:
                self.source = build_source(self.cfg)
                self.source.connect()
            except Exception as exc:
                self.source = old
                raise AppError("source_failed", f"数据源切换失败：{exc}") from None
            if old and old is not self.source:
                try:
                    old.close()
                except Exception:
                    pass
            self.logs.info(f"行情源已切换为：{self.source.label}")
            return self.source.health()

    # ================================================================ 元信息
    def health(self) -> dict:
        return {
            "ok": True,
            "version": "1.0.0",
            "protocol": "simmarket-crypto-v1",
            "time": now_ts(),
            "timeframe": cfg_mod.timeframe(self.cfg),
            "data_source": self.source.health() if self.source else {"ok": False},
            "engine_running": bool(self.engine and self.engine.running),
            "last_error": self.last_error,
        }

    def strategies(self) -> list[dict]:
        return list_strategies()

    def universe(self) -> list[dict]:
        """全部可交易标的 + 最新报价。"""
        if not self.source:
            return []
        symbols = self.source.list_symbols()
        quotes = self.source.get_quotes(None)
        out = []
        for item in symbols:
            symbol = item["symbol"]
            quote = quotes.get(symbol)
            out.append({
                "symbol": symbol,
                "name": item.get("name") or symbol,
                "base": item.get("base", ""),
                "quote": item.get("quote", "USDT"),
                "sector": item.get("sector", "") or item.get("industry", ""),
                "last": round(quote.last, 6) if quote else 0.0,
                "change_pct": round(quote.change_pct * 100, 2) if quote else 0.0,
            })
        out.sort(key=lambda x: x["symbol"])
        return out

    def config_view(self) -> dict:
        """给前端看的配置（隐藏密码）。"""
        cfg = self.cfg
        data_conf = dict(cfg.get("data", {}) or {})
        broker_conf = dict(cfg.get("broker", {}) or {})
        for section in (data_conf, broker_conf):
            sub = dict(section.get("simmarket", {}) or {})
            for secret in ("password", "admin_password"):
                if sub.get(secret):
                    sub[secret] = "******"
            section["simmarket"] = sub
        return {
            "host": cfg.get("host"),
            "port": cfg.get("port"),
            "capital": cfg.get("capital"),
            "timeframe": cfg_mod.timeframe(cfg),
            "timeframe_label": cfg_mod.TIMEFRAME_LABEL[cfg_mod.timeframe(cfg)],
            "bars_per_year": cfg_mod.bars_per_year(cfg),
            "data": data_conf,
            "broker": broker_conf,
            "risk": RiskManager(cfg.get("risk", {}) or {}).describe(),
            "fees": cfg.get("fees", {}),
            "engine": cfg.get("engine", {}),
            "leverage": cfg_mod.leverage_conf(cfg),
        }

    # ================================================================ 市场时间 / 时间加速
    def _clock_source(self):
        """当前行情源的时间加速能力：返回它的 clock() 方法，不支持则返回 None。"""
        clock = getattr(self.source, "clock", None)
        return (clock if callable(clock) else None)

    def market_clock(self) -> dict:
        """市场时间 + 加速档位。行情源不支持时返回 available=False，界面自动隐藏面板。"""
        provider = self._clock_source()
        if not provider:
            return {
                "ok": True,
                "available": False,
                "source": "local",
                "accelerated": False,
                "speed_label": "实时",
                "presets": [],
                "note": "当前行情源不提供交易所时间",
            }
        try:
            info = dict(provider())
        except (HttpError, NotImplementedError) as exc:
            message = getattr(exc, "message", str(exc))
            raise AppError("clock_failed", f"读取市场时间失败：{message}", 502) from None
        info["ok"] = True
        info.setdefault("presets", [])
        return info

    def _safe_clock(self) -> dict:
        """state() 里用的兜底版本：时钟读不到也不能把整个状态接口拖垮。"""
        try:
            return self.market_clock()
        except AppError as exc:
            return {
                "ok": False, "available": False, "source": "local",
                "accelerated": False, "speed_label": "不可用",
                "presets": [], "error": exc.message,
            }

    def market_time(self, payload: dict) -> dict:
        """时间加速控制：set_speed / step / jump / reset / fast_forward。"""
        action = str(payload.get("action") or "").strip()
        handlers = {
            "set_speed": ("set_time_speed", ("minutes",)),
            "step": ("step_time", ("minutes",)),
            "jump": ("jump_time", ("at",)),
            "reset": ("reset_time", ()),
            "fast_forward": ("fast_forward", ("count",)),
        }
        if action not in handlers:
            raise AppError("bad_action",
                           "action 只能是 set_speed / step / jump / reset / fast_forward")
        method_name, args = handlers[action]
        method = getattr(self.source, method_name, None)
        if not callable(method):
            raise AppError("clock_unsupported",
                           "当前行情源不支持时间加速（需要 data.source = simmarket）")

        try:
            result = method(*[payload.get(a) for a in args])
        except HttpError as exc:
            if exc.status == 403:
                raise AppError(
                    "need_admin",
                    "时间加速需要管理员账号：请在 config.json 的 data.simmarket 里"
                    "填写 admin_username / admin_password", 403) from None
            status = 400 if exc.status in (0, 400) else 502
            raise AppError("clock_failed", f"时间控制失败：{exc.message}", status) from None
        except (TypeError, ValueError) as exc:
            raise AppError("bad_param", f"参数不合法：{exc}") from None

        # 引擎在跑的话，立刻按新时间重取 K 线，别等缓存过期
        if self.engine and self.engine.running:
            self.engine.invalidate_cache()
        self.logs.info(f"时间控制：{action} → {result.get('status', {}).get('speed_label', '')}")
        return {"ok": True, "result": result, "clock": self.market_clock()}

    # ================================================================ 市场情绪
    def sentiment(self) -> dict:
        """市场情绪：涨跌家数、多空持仓比、恐慌贪婪指数。

        接币交所时直接读交易所 /api/market/sentiment（全站行情 + 全站真实持仓）；
        本地模拟行情时用行情源的真实涨跌数据 + 本地纸面账户持仓实时计算。
        """
        provider = getattr(self.source, "sentiment", None)
        note = ""
        if callable(provider):
            try:
                info = dict(provider())
                info.setdefault("ok", True)
                info["source"] = "exchange"
                return info
            except Exception as exc:
                message = getattr(exc, "message", str(exc))
                note = f"交易所情绪接口失败，已退回本地计算：{message}"
        return self._local_sentiment(note)

    def _local_sentiment(self, note: str = "") -> dict:
        """本地行情源的情绪回退：涨跌家数与恐慌贪婪由实时涨跌计算，多空比来自本地纸面持仓。"""
        try:
            items = self.source.list_symbols() if self.source else []
        except Exception:
            items = []
        up = down = flat = 0
        changes: list[float] = []
        for it in items:
            change = safe_float(it.get("change_pct"))
            changes.append(change)
            if change > 0:
                up += 1
            elif change < 0:
                down += 1
            else:
                flat += 1
        total = len(items)
        active = up + down
        up_ratio = (up / active * 100.0) if active else 50.0
        avg_change = (sum(changes) / total) if total else 0.0
        avg_abs = (sum(abs(c) for c in changes) / total) if total else 0.0
        momentum_score = max(0.0, min(100.0, 50.0 + avg_change * 5.0))
        breadth_score = max(0.0, min(100.0, up_ratio))
        volatility_score = max(0.0, min(100.0,
                                       100.0 - max(0.0, avg_abs - 0.5) / 3.5 * 100.0))
        index = int(round(0.40 * momentum_score + 0.40 * breadth_score
                          + 0.20 * volatility_score))
        index = max(0, min(100, index))
        label = ("极度恐慌" if index <= 24 else "恐慌" if index <= 44 else
                 "中性" if index <= 55 else "贪婪" if index <= 75 else "极度贪婪")

        long_value = short_value = 0.0
        long_positions = short_positions = 0
        if self.engine is not None and getattr(self.engine, "portfolio", None):
            for pos in self.engine.portfolio.positions.values():
                if abs(pos.qty) <= 1e-12:
                    continue
                value = abs(pos.market_value)
                if pos.qty > 0:
                    long_value += value
                    long_positions += 1
                else:
                    short_value += value
                    short_positions += 1
        gross = long_value + short_value
        ratio = round(long_value / short_value, 3) if short_value > 1e-9 else None
        ts = int(self.engine.clock.now()) if self.engine is not None else now_ts()
        updated = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))
        return {
            "ok": True,
            "source": "local",
            "note": note or "本地模拟行情实时计算（多空持仓比仅统计本账户）",
            "ts": ts,
            "updated_at": updated,
            "symbol_count": total,
            "advance_decline": {
                "up": up, "down": down, "flat": flat, "total": total,
                "up_ratio": round(up_ratio, 1),
                "advance_decline_ratio": round(up / down, 2) if down else None,
                "avg_change_pct": round(avg_change, 2),
            },
            "long_short": {
                "ratio": ratio,
                "long_value": round(long_value, 2),
                "short_value": round(short_value, 2),
                "long_pct": round(long_value / gross * 100, 1) if gross > 1e-9 else None,
                "short_pct": round(short_value / gross * 100, 1) if gross > 1e-9 else None,
                "long_positions": long_positions,
                "short_positions": short_positions,
                "long_accounts": 1 if long_positions else 0,
                "short_accounts": 1 if short_positions else 0,
            },
            "fear_greed": {
                "index": index,
                "label": label,
                "components": {
                    "momentum": round(momentum_score, 1),
                    "breadth": round(breadth_score, 1),
                    "volatility": round(volatility_score, 1),
                    "rsi": None,
                },
                "volatility_ratio": None,
            },
        }

    # ================================================================ 会话控制
    @staticmethod
    def _resolve_leverage(payload: dict, lev_conf: dict) -> float:
        """解析并校验杠杆倍数（1 ~ 有效上限），非法值抛 AppError。"""
        raw_lev = payload.get("leverage", lev_conf["default"])
        leverage = safe_float(raw_lev, float("nan"))
        if leverage != leverage or leverage < 1 or leverage > lev_conf["max"]:
            raise AppError("bad_leverage",
                           f"杠杆倍数需在 1 ~ {lev_conf['max']:g} 倍之间")
        return round(leverage, 2)

    @staticmethod
    def _symbol_list(payload: dict) -> list[str]:
        """把请求里的 symbols 规范成去空白的字符串列表。"""
        raw = payload.get("symbols") or []
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        return [str(s).strip() for s in raw if str(s).strip()]

    def start_session(self, payload: dict) -> dict:
        """启动模拟实盘 / 交易验证。

        payload:
            mode:     'auto' 全自动 | 'semi' 半自动
            strategy: 策略 key
            params:   策略参数
            symbols:  标的列表（半自动必填；全自动留空表示全市场）
            capital:  初始资金（可选）
        """
        with self._lock:
            if self.engine and self.engine.running:
                raise AppError("already_running", "引擎已在运行中，请先停止")

            mode = str(payload.get("mode") or "auto").strip().lower()
            if mode not in ("auto", "semi"):
                raise AppError("bad_mode", "运行模式只能是 auto 或 semi")

            strategy_key = str(payload.get("strategy") or "ma_cross").strip()
            if not has_strategy(strategy_key):
                raise AppError("bad_strategy", f"未知策略：{strategy_key}")
            params = payload.get("params")
            strategy = get_strategy(strategy_key, params if isinstance(params, dict) else {})

            symbols = self._symbol_list(payload)
            if mode == "semi" and not symbols:
                raise AppError("no_symbols", "半自动模式请先选择要盯的币种")

            if not symbols:
                symbols = [item["symbol"] for item in self.source.list_symbols()]
            if not symbols:
                raise AppError("no_universe", "行情源没有返回任何标的")

            valid = {item["symbol"] for item in self.source.list_symbols()}
            unknown = [s for s in symbols if s not in valid]
            if unknown:
                raise AppError("unknown_symbol",
                               f"以下交易对不在行情源中：{', '.join(unknown[:5])}")

            capital = safe_float(payload.get("capital"), safe_float(self.cfg.get("capital"), 1e5))
            if capital <= 0:
                raise AppError("bad_capital", "初始资金必须大于 0")

            # 杠杆倍数：1 = 不加杠杆；超过上限直接拒绝
            lev_conf = cfg_mod.leverage_conf(self.cfg)
            leverage = self._resolve_leverage(payload, lev_conf)

            # 纸面通道需要最新报价来撮合
            broker = build_broker(
                self.cfg,
                lambda sym: self.source.get_quote(sym),
            )
            try:
                broker.connect()
            except BrokerError as exc:
                raise AppError("broker_failed", exc.message) from None
            except Exception as exc:
                message = getattr(exc, "message", str(exc))
                raise AppError("broker_failed", f"交易通道连接失败：{message}") from None

            # 接币交所时，杠杆是交易所账户的属性：先同步过去，引擎再按账户对账
            if getattr(broker, "external", False) and callable(getattr(broker, "set_leverage", None)):
                try:
                    broker.set_leverage(leverage)
                except BrokerError as exc:
                    raise AppError("leverage_failed",
                                   f"设置交易所杠杆失败：{exc.message}") from None
                except Exception as exc:
                    raise AppError("leverage_failed",
                                   f"设置交易所杠杆失败：{exc}") from None

            engine = LiveEngine(self.cfg, self.source, broker, strategy,
                                symbols, mode=mode, capital=capital,
                                periods_per_year=cfg_mod.bars_per_year(self.cfg),
                                leverage=leverage)
            self.engine = engine
            engine.start()
            self.logs.info(
                f"会话已启动：{mode} / {strategy.name} / {len(symbols)} 个标的"
                + (f" / {leverage:g}x 杠杆" if leverage > 1 else "")
            )
            return engine.state()

    def stop_session(self) -> dict:
        with self._lock:
            if not self.engine:
                return {"ok": True, "message": "当前没有运行中的会话"}
            self.engine.stop("用户手动停止")
            state = self.engine.state()
            return {"ok": True, "state": state}

    def pause_session(self) -> dict:
        if not self.engine:
            raise AppError("not_running", "当前没有运行中的会话")
        self.engine.pause()
        return {"ok": True}

    def resume_session(self) -> dict:
        if not self.engine:
            raise AppError("not_running", "当前没有运行中的会话")
        self.engine.resume()
        return {"ok": True}

    def confirm_order(self, order_id: int) -> dict:
        if not self.engine:
            raise AppError("not_running", "当前没有运行中的会话")
        try:
            return self.engine.confirm(order_id)
        except ValueError as exc:
            raise AppError("bad_order", str(exc)) from None

    def reject_order(self, order_id: int) -> dict:
        if not self.engine:
            raise AppError("not_running", "当前没有运行中的会话")
        try:
            return self.engine.reject(order_id)
        except ValueError as exc:
            raise AppError("bad_order", str(exc)) from None

    def cancel_order(self, order_id: int) -> dict:
        if not self.engine:
            raise AppError("not_running", "当前没有运行中的会话")
        try:
            return self.engine.cancel(order_id)
        except ValueError as exc:
            raise AppError("bad_order", str(exc)) from None

    def manual_order(self, payload: dict) -> dict:
        """手动下单，用来验证撮合链路。"""
        if not self.engine or not self.engine.running:
            raise AppError("not_running", "请先启动会话，再手动下单验证撮合")
        try:
            return self.engine.place_manual(payload)
        except ValueError as exc:
            raise AppError("bad_order", str(exc)) from None

    def state(self) -> dict:
        if self.engine:
            return self.engine.state()
        capital = safe_float(self.cfg.get("capital"), 1e5)
        clock = self._safe_clock()
        risk = RiskManager(self.cfg.get("risk", {}) or {})
        broker_type = (self.cfg.get("broker", {}) or {}).get("type", "paper")
        broker_info = ({"name": "simmarket", "label": "SimMarket 币交所", "external": True}
                       if broker_type == "simmarket"
                       else {"name": "paper", "label": "本地订单簿撮合", "external": False})

        # 重启后还没开会话时，别凭空造一个「10 万空仓」的账户 ——
        # 那正是用户看到的「钱被重置了」。有存档就按存档展示上次的账。
        lev_conf = cfg_mod.leverage_conf(self.cfg)
        account = Portfolio(capital, leverage=lev_conf["default"])
        equity: list[dict] = []
        trade_log: list[dict] = []
        day_start = capital
        trading_day = clock.get("trading_day", "")
        halted = False
        restored = False
        loaded = state_store.load_account()
        if loaded:
            saved, saved_account = loaded
            rebuilt = Portfolio.from_state(saved_account)
            if rebuilt is not None:
                account = rebuilt
                capital = rebuilt.initial_capital
                equity = [p for p in (saved.get("equity") or [])
                          if isinstance(p, dict)][-1000:]
                trade_log = [t for t in (saved.get("trade_log") or [])
                             if isinstance(t, dict)][-500:]
                day_start = safe_float(saved.get("day_start_asset")) or account.total_asset
                trading_day = str(saved.get("trading_day") or "") or trading_day
                halted = bool(saved.get("halted_today"))
                restored = True

        snapshot = account.snapshot()
        return {
            "running": False,
            "paused": False,
            "mode": "auto",
            "strategy": None,
            "symbols": [],
            "account": snapshot,
            "quotes": [],
            "pending": [],
            "open_orders": [],
            "orders": [],
            "equity": equity,
            "scan": [],
            "signals": [],
            "logs": self.logs.all()[-40:],
            "risk": risk.describe(),
            "performance": compute_metrics(equity, trade_log, capital,
                                           cfg_mod.bars_per_year(self.cfg)),
            "data_source": ({"name": self.source.name, "label": self.source.label}
                            if self.source else {}),
            "broker": broker_info,
            "started_at": 0,
            "last_tick": 0,
            "tick_count": 0,
            "trading_day": trading_day,
            "market_clock": clock,
            "day_start_asset": round(day_start, 2),
            "day_pnl": round(snapshot["total_asset"] - day_start, 2),
            "day_pnl_pct": round((snapshot["total_asset"] - day_start) / day_start * 100, 2)
            if day_start else 0.0,
            "halted_today": halted,
            "last_error": "",
            "restored": restored,
            # 没有运行中的会话时拿不到交易所账户，只能展示本地存档
            "account_source": "local",
            "account_synced_at": 0,
            "leverage_config": lev_conf,
        }

    # ================================================================ 行情细节
    def klines(self, symbol: str, limit: int = 300) -> dict:
        """给 K 线图用的数据。"""
        symbol = str(symbol or "").strip()
        if not symbol:
            raise AppError("bad_symbol", "缺少交易对")
        limit = max(30, min(int(safe_float(limit, 300)), 1500))
        try:
            bars = self.source.get_bars(symbol, limit=limit)
        except Exception as exc:
            raise AppError("klines_failed", f"读取 K 线失败：{exc}") from None
        if not bars:
            raise AppError("no_data", f"{symbol} 没有 K 线数据", 404)
        quote = self.source.get_quote(symbol)
        return {
            "ok": True,
            "symbol": symbol,
            "name": quote.name if quote else symbol,
            "timeframe": cfg_mod.timeframe(self.cfg),
            "items": [b.to_dict() for b in bars],
        }

    def depth(self, symbol: str) -> dict:
        """合成订单簿快照，让用户看到「大单会怎么成交」。"""
        symbol = str(symbol or "").strip()
        quote = self.source.get_quote(symbol) if symbol else None
        if not quote:
            raise AppError("no_data", f"{symbol} 没有行情", 404)
        matcher = MatchingEngine(self.cfg.get("fees", {}) or {})
        book = matcher.book(quote)
        return {"ok": True, **book.to_dict(8)}

    # ================================================================ 回测
    def run_backtest(self, payload: dict) -> dict:
        """同步跑一次回测。

        payload:
            strategy: 策略 key
            params:   参数
            symbols:  标的列表（空=全部）
            capital:  初始资金
            days:     取多少根历史 K 线（默认 2000）
        """
        if self.engine and self.engine.running:
            raise AppError("engine_running", "请先停止运行中的引擎，避免抢占行情源")

        strategy_key = str(payload.get("strategy") or "ma_cross").strip()
        if not has_strategy(strategy_key):
            raise AppError("bad_strategy", f"未知策略：{strategy_key}")
        params = payload.get("params")
        strategy = get_strategy(strategy_key, params if isinstance(params, dict) else {})

        days = max(120, min(int(safe_float(payload.get("days"), 2000)), 3600))
        capital = safe_float(payload.get("capital"), safe_float(self.cfg.get("capital"), 1e5))
        if capital <= 0:
            raise AppError("bad_capital", "初始资金必须大于 0")
        lev_conf = cfg_mod.leverage_conf(self.cfg)
        leverage = self._resolve_leverage(payload, lev_conf)

        all_symbols = self.source.list_symbols()
        names = {item["symbol"]: item.get("name", "") for item in all_symbols}
        symbols = self._symbol_list(payload)
        if not symbols:
            symbols = [item["symbol"] for item in all_symbols]
        if not symbols:
            raise AppError("no_universe", "行情源没有返回任何标的")

        bars_map = {}
        for symbol in symbols:
            try:
                bars = self.source.get_bars(symbol, limit=days)
            except Exception:
                bars = []
            if bars:
                bars_map[symbol] = bars

        if not bars_map:
            raise AppError("no_data", "没有取到历史行情，无法回测")

        engine = BacktestEngine(self.cfg.get("risk", {}) or {},
                                self.cfg.get("fees", {}) or {},
                                cfg_mod.bars_per_year(self.cfg),
                                leverage_conf=lev_conf)
        result = engine.run(strategy, bars_map, capital, names, leverage=leverage)
        result["ran_at"] = now_ts()
        result["timeframe"] = cfg_mod.timeframe(self.cfg)
        result["request"] = {
            "strategy": strategy_key,
            "params": strategy.params,
            "symbols": symbols,
            "capital": capital,
            "days": days,
            "leverage": leverage,
        }
        self.last_backtest = result
        self.logs.info(
            f"回测完成：{strategy.name}｜{len(bars_map)} 个标的｜"
            f"{leverage:g}x 杠杆｜收益 {result['metrics']['total_return']}%"
        )
        return result

    def get_last_backtest(self) -> dict | None:
        return self.last_backtest

    # ================================================================ 自定义策略
    def custom_catalog(self) -> dict:
        return {
            "ok": True,
            "indicators": indicator_catalog(),
            "operators": operator_catalog(),
            "max_rules": 8,
        }

    def custom_list(self) -> dict:
        return {"ok": True, "items": load_custom(force=True)}

    def custom_create(self, payload: dict) -> dict:
        try:
            definition = create_custom(payload)
        except RuleError as exc:
            raise AppError("bad_rule", str(exc)) from None
        self.logs.info(f"新增自定义策略：{definition['name']}")
        return {"ok": True, "item": definition}

    def custom_update(self, key: str, payload: dict) -> dict:
        try:
            definition = update_custom(key, payload)
        except RuleError as exc:
            raise AppError("bad_rule", str(exc)) from None
        self.logs.info(f"更新自定义策略：{definition['name']}")
        return {"ok": True, "item": definition}

    def custom_delete(self, key: str) -> dict:
        try:
            delete_custom(key)
        except RuleError as exc:
            raise AppError("bad_rule", str(exc)) from None
        self.logs.info(f"删除自定义策略：{key}")
        return {"ok": True}
