"""QuantCore 杠杆（保证金）功能测试。

覆盖：组合借款/还款/计息/强平判断、风控购买力放大、回测杠杆与强平、
纸面实盘杠杆下单、接口层杠杆参数校验、与币交所杠杆字段同步。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.core.models import Bar, Signal  # noqa: E402
from quantcore.core.portfolio import Portfolio  # noqa: E402
from quantcore.data.mock_source import MockSource  # noqa: E402
from quantcore.engine.backtest import BacktestEngine  # noqa: E402
from quantcore.engine.live import LiveEngine  # noqa: E402
from quantcore.engine.risk import RiskManager  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402
from quantcore.strategies.base import Strategy  # noqa: E402

LEV_CONF = {"borrow_rate_daily": 0.0005, "maintenance_ratio": 0.05, "max": 10.0}
FEES = {"taker_rate": 0.0008, "maker_rate": 0.0004, "slippage_bps": 4}


class BuyOnceStrategy(Strategy):
    """测试用：第 warmup 根给一次买入信号，之后不再操作。"""
    key = "buy_once"
    name = "买一次"

    @property
    def warmup(self) -> int:
        return 5

    def evaluate(self, symbol, bars, position, index=-1):
        if position is None and index == self.warmup:
            return Signal(symbol=symbol, action="buy", score=90,
                          reason="测试买入", price=bars[index].close)
        return None


class PortfolioLeverageTest(unittest.TestCase):
    def test_01_one_x_behavior_unchanged(self) -> None:
        pf = Portfolio(1000.0)
        self.assertEqual(pf.leverage, 1.0)
        self.assertTrue(pf.buy("BTC/USDT", 1.0, 500.0, 0.4))
        self.assertAlmostEqual(pf.debt, 0.0, places=8)
        self.assertAlmostEqual(pf.cash, 499.6, places=6)
        self.assertAlmostEqual(pf.total_asset, 999.6, places=6)
        # 1x 下现金不够全额直接拒绝
        self.assertFalse(pf.buy("BTC/USDT", 2.0, 500.0, 0.0))

    def test_02_leveraged_buy_borrows_and_keeps_equity(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        self.assertTrue(pf.buy("BTC/USDT", 0.25, 96000.0, 19.2))
        # 名义 24000，自有保证金 8000 + 手续费 19.2，现金 10000 → 借入 14019.2
        self.assertAlmostEqual(pf.debt, 14019.2, places=4)
        self.assertAlmostEqual(pf.cash, 0.0, places=6)
        self.assertAlmostEqual(pf.market_value, 24000.0, places=4)
        # 权益 = 现金 + 市值 - 负债 = 10000 - 手续费
        self.assertAlmostEqual(pf.total_asset, 10000.0 - 19.2, places=4)
        self.assertIsNotNone(pf.margin_ratio)

    def test_03_margin_check_blocks_oversized_buy(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        # 名义 48000 / 3 = 16000 > 10000 现金 → 拒绝
        self.assertFalse(pf.buy("BTC/USDT", 0.5, 96000.0, 0.0))
        self.assertEqual(pf.debt, 0.0)
        self.assertAlmostEqual(pf.cash, 10000.0, places=6)

    def test_04_sell_repays_debt(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        pf.buy("BTC/USDT", 0.25, 96000.0, 19.2)
        debt = pf.debt
        self.assertGreater(debt, 0.0)
        self.assertTrue(pf.sell("BTC/USDT", 0.25, 96000.0, 19.2))
        self.assertAlmostEqual(pf.debt, 0.0, places=6)
        self.assertAlmostEqual(pf.cash, 10000.0 - 38.4, places=4)
        self.assertAlmostEqual(pf.total_asset, 10000.0 - 38.4, places=4)

    def test_05_interest_accrues_on_debt(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        pf.buy("BTC/USDT", 0.25, 96000.0, 19.2)
        debt0 = pf.debt
        interest = pf.accrue_interest(86400, 0.0005)
        self.assertAlmostEqual(interest, debt0 * 0.0005, places=6)
        self.assertAlmostEqual(pf.debt, debt0 * 1.0005, places=6)
        self.assertAlmostEqual(pf.total_interest, debt0 * 0.0005, places=6)
        # 无负债或时间为 0 不计息
        self.assertEqual(Portfolio(1000.0, 3.0).accrue_interest(86400, 0.0005), 0.0)
        self.assertEqual(pf.accrue_interest(0, 0.0005), 0.0)

    def test_06_liquidation_trigger(self) -> None:
        pf = Portfolio(10000.0, leverage=5.0)
        pf.buy("BTC/USDT", 0.4, 96000.0, 30.72)   # 名义 38400，借入 ~28430
        pf.update_prices({"BTC/USDT": 96000.0})
        self.assertFalse(pf.is_liquidatable(0.05))
        # 市值跌到 负债/0.95 以下 → 权益/市值 < 5%
        trigger_price = pf.debt / 0.95 / 0.4
        pf.update_prices({"BTC/USDT": trigger_price * 0.97})
        self.assertTrue(pf.is_liquidatable(0.05))

    def test_07_state_round_trip_keeps_leverage_fields(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        pf.buy("BTC/USDT", 0.25, 96000.0, 19.2)
        pf.accrue_interest(3600, 0.0005)
        restored = Portfolio.from_state(pf.to_state())
        self.assertIsNotNone(restored)
        self.assertEqual(restored.leverage, 3.0)
        self.assertAlmostEqual(restored.debt, pf.debt, places=6)
        self.assertAlmostEqual(restored.total_interest, pf.total_interest, places=8)
        self.assertAlmostEqual(restored.total_asset, pf.total_asset, places=6)
        snap = restored.snapshot()
        self.assertEqual(snap["leverage"], 3.0)
        self.assertGreater(snap["debt"], 0.0)
        self.assertIsNotNone(snap["margin_ratio"])


    def test_08_hundred_x_defaults_and_maintenance_cap(self) -> None:
        conf = cfg_mod.leverage_conf({})
        self.assertEqual(conf["max"], 100.0)
        self.assertAlmostEqual(conf["maintenance_ratio"], 0.005, places=6)
        # 维持线调高到 5% → 有效上限自动收紧到 10 倍，避免开仓即强平
        capped = cfg_mod.leverage_conf({"leverage": {"max": 100, "maintenance_ratio": 0.05}})
        self.assertEqual(capped["max"], 10.0)
        self.assertEqual(capped["default"], 1.0)
        # 100 倍买入：初始保证金率约 10%（只买了 1 BTC），不会立刻触发强平
        pf = Portfolio(10000.0, leverage=100.0)
        self.assertTrue(pf.buy("BTC/USDT", 1.0, 96000.0, 76.8))
        self.assertGreater(pf.debt, 80000.0)
        self.assertFalse(pf.is_liquidatable(0.005))
        self.assertGreater(pf.margin_ratio, 0.5)


class RiskLeverageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.risk = RiskManager({
            "max_positions": 4, "max_position_pct": 0.30, "max_order_pct": 0.25,
            "stop_loss_pct": 0.5, "take_profit_pct": 0.9, "trailing_stop_pct": 0.0,
            "max_daily_loss_pct": 0.9, "min_cash_pct": 0.05,
            "qty_step": 0.0001, "min_notional": 10,
        })
        self.signal = Signal(symbol="BTC/USDT", action="buy", score=80, price=100.0)

    def test_01_one_x_budget_unchanged(self) -> None:
        pf = Portfolio(10000.0)
        pf.update_prices({})
        qty, note = self.risk.plan_buy(pf, self.signal, 100.0)
        # 单笔上限 25% × 10000 = 2500 → 25 个
        self.assertAlmostEqual(qty, 25.0, places=4)
        self.assertIn("2,500", note)

    def test_02_leverage_scales_buying_power_and_caps(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        qty, note = self.risk.plan_buy(pf, self.signal, 100.0)
        # 单笔上限 25% × 10000 × 3 = 7500 → 75 个
        self.assertAlmostEqual(qty, 75.0, places=4)
        self.assertIn("3x", note)

    def test_03_buying_power_limited_by_cash(self) -> None:
        # 权益 10000、现金只剩 1000（其余 9000 是持仓）：
        # 购买力 = (1000 - 500) × 3 = 1500，小于单笔/单币上限 → 只能买 15 个
        from quantcore.core.models import Position
        pf = Portfolio(10000.0, leverage=3.0)
        pf.cash = 1000.0
        pf.positions["ETH/USDT"] = Position(symbol="ETH/USDT", qty=3.0,
                                            avg_cost=3000.0, last=3000.0, peak=3000.0)
        qty, _ = self.risk.plan_buy(pf, self.signal, 100.0)
        self.assertAlmostEqual(qty, 15.0, places=4)


def make_bars(prices: list[tuple[float, float]]) -> list[Bar]:
    """prices: [(open, close), ...] → 1 小时 K 线序列。"""
    out = []
    for i, (open_p, close_p) in enumerate(prices):
        out.append(Bar(ts=1_700_000_000 + i * 3600, open=open_p,
                       high=max(open_p, close_p) + 1, low=min(open_p, close_p) - 1,
                       close=close_p, volume=1000.0))
    return out


RISK = {"qty_step": 0.0001, "min_notional": 10, "max_positions": 3,
        "max_position_pct": 0.5, "max_order_pct": 0.5, "stop_loss_pct": 0.9,
        "take_profit_pct": 0.9, "trailing_stop_pct": 0.0, "max_daily_loss_pct": 0.9,
        "min_cash_pct": 0.05}


class BacktestLeverageTest(unittest.TestCase):
    def test_01_leverage_increases_position_and_fees(self) -> None:
        bars = make_bars([(100.0, 100.0)] * 30)
        engine = BacktestEngine(RISK, FEES, 8760, LEV_CONF)
        one = engine.run(BuyOnceStrategy(), {"BTC/USDT": bars}, 100000.0,
                         {"BTC/USDT": "比特币"}, leverage=1.0)
        three = engine.run(BuyOnceStrategy(), {"BTC/USDT": bars}, 100000.0,
                           {"BTC/USDT": "比特币"}, leverage=3.0)
        self.assertTrue(one["ok"] and three["ok"])
        self.assertEqual(three["leverage"], 3.0)
        self.assertEqual(three["final"]["leverage"], 3.0)
        # 1x：5 万名义；3x：15 万名义（单笔/单币上限 50% × 3）
        self.assertAlmostEqual(one["final"]["market_value"], 50000.0, delta=200.0)
        self.assertAlmostEqual(three["final"]["market_value"], 150000.0, delta=500.0)
        self.assertAlmostEqual(one["final"]["debt"], 0.0, places=2)
        # 15 万名义里自有 10 万、借入约 5 万（借款只补现金不足的部分）
        self.assertGreater(three["final"]["debt"], 45000.0)
        self.assertLess(three["final"]["debt"], 60000.0)
        # 杠杆不改变权益公式：3x 只多付了手续费，权益仍约为本金
        self.assertLess(three["final"]["total_asset"], 100000.0)
        self.assertGreater(three["final"]["total_asset"], 99500.0)
        self.assertGreater(three["final"]["total_interest"], 0.0)
        self.assertAlmostEqual(
            three["final"]["total_asset"],
            round(three["final"]["cash"] + three["final"]["frozen_cash"]
                  + three["final"]["market_value"] - three["final"]["debt"], 2),
            places=2)

    def test_02_forced_liquidation_on_crash(self) -> None:
        # 前 10 根 100，第 11 根暴跌到 62（未触发 90% 止损，但击穿 5% 维持保证金线）
        prices = [(100.0, 100.0)] * 10 + [(100.0, 62.0)] + [(62.0, 62.0)] * 25
        bars = make_bars(prices)
        engine = BacktestEngine(RISK, FEES, 8760, LEV_CONF)
        result = engine.run(BuyOnceStrategy(), {"BTC/USDT": bars}, 100000.0,
                            {"BTC/USDT": "比特币"}, leverage=5.0)
        self.assertGreaterEqual(result["liquidations"], 1)
        self.assertEqual(result["final"]["position_count"], 0)
        self.assertAlmostEqual(result["final"]["debt"], 0.0, places=2)
        self.assertGreater(result["final"]["cash"], 0.0)
        reasons = [t["reason"] for t in result["trades"]]
        self.assertTrue(any("强制平仓" in r for r in reasons))

    def test_03_bad_leverage_rejected_by_app(self) -> None:
        app = _make_app()
        try:
            from quantcore.api.app import AppError
            with self.assertRaises(AppError):
                app.run_backtest({"strategy": "ma_cross", "days": 300, "leverage": 0})
            with self.assertRaises(AppError):
                app.run_backtest({"strategy": "ma_cross", "days": 300, "leverage": 150})
            res = app.run_backtest({"strategy": "ma_cross", "days": 300, "leverage": 3})
            self.assertEqual(res["leverage"], 3.0)
            self.assertEqual(res["request"]["leverage"], 3.0)
            res100 = app.run_backtest({"strategy": "ma_cross", "days": 300, "leverage": 100})
            self.assertEqual(res100["leverage"], 100.0)
        finally:
            app.source.close()


def _make_app(cfg_extra: dict | None = None):
    from quantcore.api.app import App
    cfg = {
        "host": "127.0.0.1", "port": 0, "capital": 10000.0,
        "data": {"source": "mock", "timeframe": "1h",
                 "mock_bar_seconds": 6, "mock_history_bars": 400},
        "broker": {"type": "paper"},
        "risk": {"qty_step": 0.0001, "min_notional": 10},
        "fees": FEES,
        "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
        "leverage": {"default": 1.0, "max": 100.0,
                     "borrow_rate_daily": 0.0005, "maintenance_ratio": 0.005},
    }
    if cfg_extra:
        cfg.update(cfg_extra)
    return App(cfg)


class AppLeverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="qc-lev-")
        cls._orig_state = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(cls.tmpdir, "state.json")
        cls.app = _make_app()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.app.engine and cls.app.engine.running:
            cls.app.engine.stop("测试结束")
        cfg_mod.STATE_PATH = cls._orig_state
        for name in os.listdir(cls.tmpdir):
            try:
                os.unlink(os.path.join(cls.tmpdir, name))
            except OSError:
                pass
        os.rmdir(cls.tmpdir)

    def test_01_config_view_has_leverage(self) -> None:
        view = self.app.config_view()
        self.assertIn("leverage", view)
        self.assertEqual(view["leverage"]["max"], 100.0)
        self.assertIn("leverage_config", self.app.state())

    def test_02_paper_session_uses_leverage_and_borrows(self) -> None:
        if os.path.exists(cfg_mod.STATE_PATH):
            os.unlink(cfg_mod.STATE_PATH)
        started = self.app.start_session({
            "mode": "semi", "strategy": "ma_cross", "symbols": ["BTC/USDT"],
            "capital": 10000, "leverage": 3,
        })
        self.assertTrue(started["running"])
        self.assertEqual(started["account"]["leverage"], 3.0)
        self.assertEqual(self.app.engine.portfolio.leverage, 3.0)

        # 等引擎第一轮 tick 把报价准备好
        for _ in range(40):
            if self.app.engine.quotes:
                break
            time.sleep(0.2)
        self.assertTrue(self.app.engine.quotes, "引擎没有取到行情")

        res = self.app.manual_order({
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.25,
        })
        order = res["order"]
        self.assertIn(order["status"], ("filled", "partial"))
        self.assertGreater(order["filled_qty"], 0.24)

        state = self.app.state()
        acc = state["account"]
        self.assertEqual(acc["leverage"], 3.0)
        self.assertGreater(acc["debt"], 0.0, "3x 杠杆下 2.4 万名义买单应产生借款")
        self.assertAlmostEqual(acc["cash"], 0.0, places=2)
        self.assertGreater(acc["position_count"], 0)
        self.assertIsNotNone(acc["margin_ratio"])
        self.assertAlmostEqual(
            acc["total_asset"],
            round(acc["cash"] + acc["frozen_cash"] + acc["market_value"] - acc["debt"], 2),
            places=2)

        stopped = self.app.stop_session()
        self.assertTrue(stopped["ok"])

    def test_03_session_rejects_bad_leverage(self) -> None:
        from quantcore.api.app import AppError
        with self.assertRaises(AppError):
            self.app.start_session({
                "mode": "semi", "strategy": "ma_cross", "symbols": ["BTC/USDT"],
                "capital": 10000, "leverage": 0.5,
            })
        with self.assertRaises(AppError):
            self.app.start_session({
                "mode": "semi", "strategy": "ma_cross", "symbols": ["BTC/USDT"],
                "capital": 10000, "leverage": 150,
            })


class ExchangeLeverageSyncTest(unittest.TestCase):
    """接币交所时：杠杆/负债以交易所账户为准同步到本地组合与状态输出。"""

    class FakeExchange:
        name = "simmarket"
        label = "SimMarket 币交所"
        external = True

        def __init__(self):
            self.account = {
                "cash": 100.0, "frozen_cash": 0.0, "market_value": 5000.0,
                "total_asset": 4800.0, "initial_capital": 1000.0,
                "total_pnl": 3800.0, "total_pnl_pct": 380.0,
                "realized_pnl": 0.0, "total_fee": 1.0, "position_count": 1,
                "leverage": 5.0, "debt": 300.0, "total_interest": 2.5,
                "margin_ratio": 96.0, "buying_power": 500.0,
                "positions": [{"symbol": "BTC/USDT", "name": "比特币", "qty": 0.05,
                               "avg_cost": 96000.0, "last": 100000.0,
                               "market_value": 5000.0, "pnl": 200.0,
                               "pnl_pct": 4.17}],
            }
            self.leverage_calls = []

        def get_account(self):
            return dict(self.account)

        def set_leverage(self, lev):
            self.leverage_calls.append(lev)
            return {"ok": True, "leverage": lev}

    def test_01_engine_syncs_leverage_and_debt(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="qc-lev-sync-")
        orig = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(tmpdir, "state.json")
        source = MockSource(bar_seconds=6, history_bars=200, timeframe_seconds=3600)
        source.connect()
        try:
            cfg = {
                "capital": 100000.0,
                "data": {"source": "mock", "timeframe": "1h",
                         "mock_bar_seconds": 6, "mock_history_bars": 200},
                "broker": {"type": "simmarket"},
                "risk": {"qty_step": 0.0001, "min_notional": 10},
                "fees": FEES,
                "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
            }
            broker = self.FakeExchange()
            engine = LiveEngine(cfg, source, broker, get_strategy("ma_cross", {}),
                                ["BTC/USDT"], mode="auto", capital=100000.0)
            state = engine.state()
            self.assertEqual(state["account_source"], "exchange")
            acc = state["account"]
            self.assertEqual(acc["leverage"], 5.0)
            self.assertEqual(acc["debt"], 300.0)
            self.assertEqual(acc["margin_ratio"], 96.0)
            self.assertEqual(engine.portfolio.leverage, 5.0)
            self.assertAlmostEqual(engine.portfolio.debt, 300.0, places=6)
            self.assertAlmostEqual(engine.portfolio.total_asset, 4800.0, places=2)
        finally:
            source.close()
            cfg_mod.STATE_PATH = orig
            for name in os.listdir(tmpdir):
                try:
                    os.unlink(os.path.join(tmpdir, name))
                except OSError:
                    pass
            os.rmdir(tmpdir)


if __name__ == "__main__":
    unittest.main()
