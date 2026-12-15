"""QuantCore 做多做空（双向持仓）测试。

覆盖：组合开空/平空盈亏、保证金校验、多空互斥、风控做空与空头止损、
回测做空与空头强平、内置策略「允许做空」信号、纸面实盘手动做空/平空、
接入币交所时空头持仓与保证金率同步。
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

FEES = {"taker_rate": 0.0008, "maker_rate": 0.0004, "slippage_bps": 4}
LEV_CONF = {"borrow_rate_daily": 0.0005, "maintenance_ratio": 0.05, "max": 100.0}
RISK = {"qty_step": 0.0001, "min_notional": 10, "max_positions": 3,
        "max_position_pct": 0.5, "max_order_pct": 0.5, "stop_loss_pct": 0.10,
        "take_profit_pct": 0.20, "trailing_stop_pct": 0.0, "max_daily_loss_pct": 0.9,
        "min_cash_pct": 0.05}


class ShortThenCoverStrategy(Strategy):
    """测试用：第 5 根开空，第 10 根平空。"""
    key = "short_cover"
    name = "做空再平空"

    @property
    def warmup(self) -> int:
        return 5

    def evaluate(self, symbol, bars, position, index=-1):
        if position is None and index == 5:
            return Signal(symbol=symbol, action="short", score=80,
                          reason="测试开空", price=bars[index].close)
        if position and position.get("direction") == "short" and index == 10:
            return Signal(symbol=symbol, action="cover", score=80,
                          reason="测试平空", price=bars[index].close)
        return None


def make_bars(prices: list[tuple[float, float]]) -> list[Bar]:
    out = []
    for i, (open_p, close_p) in enumerate(prices):
        out.append(Bar(ts=1_700_000_000 + i * 3600, open=open_p,
                       high=max(open_p, close_p) + 1, low=min(open_p, close_p) - 1,
                       close=close_p, volume=1000.0))
    return out


class PortfolioShortTest(unittest.TestCase):
    def test_01_open_short_and_cover_with_profit(self) -> None:
        pf = Portfolio(10000.0, leverage=1.0)
        self.assertTrue(pf.open_short("BTC/USDT", 0.1, 96000.0, 7.68))
        pos = pf.position("BTC/USDT")
        self.assertEqual(pos.direction, "short")
        self.assertAlmostEqual(pos.qty, -0.1, places=8)
        self.assertAlmostEqual(pos.market_value, -9600.0, places=4)
        self.assertAlmostEqual(pf.cash, 10000.0 + 9600.0 - 7.68, places=4)
        self.assertAlmostEqual(pf.debt, 0.0, places=8)
        # 权益 = 现金 + 负市值 = 本金 - 手续费
        self.assertAlmostEqual(pf.total_asset, 10000.0 - 7.68, places=4)
        self.assertAlmostEqual(pf.gross_value, 9600.0, places=4)

        # 价格跌 20% 后平空 → 空头盈利
        pf.update_prices({"BTC/USDT": 76800.0})
        self.assertAlmostEqual(pf.total_asset, 10000.0 - 7.68 + 1920.0, places=4)
        self.assertAlmostEqual(pf.margin_ratio, pf.total_asset / 7680.0 * 100, places=4)
        self.assertTrue(pf.cover("BTC/USDT", 0.1, 76800.0, 6.14))
        self.assertIsNone(pf.position("BTC/USDT"))
        self.assertAlmostEqual(pf.total_asset, 10000.0 - 7.68 + 1920.0 - 6.14, places=4)
        self.assertGreater(pf.realized_pnl, 1900.0)

    def test_02_short_margin_check_with_leverage(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        # 名义 2.4 万 / 3 = 8 千保证金 ≤ 1 万 → 可以
        self.assertTrue(pf.open_short("BTC/USDT", 0.25, 96000.0, 19.2))
        # 再加空 0.5（名义 4.8 万，总敞口 7.2 万 / 3 = 2.4 万 > 1 万）→ 拒绝
        self.assertFalse(pf.open_short("BTC/USDT", 0.5, 96000.0, 0.0))

    def test_03_long_short_conflict_rejected(self) -> None:
        pf = Portfolio(10000.0, leverage=1.0)
        self.assertTrue(pf.buy("BTC/USDT", 0.01, 96000.0, 0.77))
        self.assertFalse(pf.open_short("BTC/USDT", 0.01, 96000.0, 0.0))
        pf2 = Portfolio(10000.0, leverage=1.0)
        self.assertTrue(pf2.open_short("BTC/USDT", 0.01, 96000.0, 0.77))
        self.assertFalse(pf2.buy("BTC/USDT", 0.01, 96000.0, 0.0))
        self.assertFalse(pf2.sell("BTC/USDT", 0.01, 96000.0, 0.0))

    def test_04_state_round_trip_keeps_short_position(self) -> None:
        pf = Portfolio(10000.0, leverage=3.0)
        pf.open_short("BTC/USDT", 0.25, 96000.0, 19.2)
        restored = Portfolio.from_state(pf.to_state())
        pos = restored.position("BTC/USDT")
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos.qty, -0.25, places=8)
        self.assertAlmostEqual(pos.avg_cost, 96000.0, places=4)
        self.assertAlmostEqual(restored.total_asset, pf.total_asset, places=4)
        self.assertEqual(restored.snapshot()["positions"][0]["direction"], "short")

    def test_05_short_liquidation_trigger_on_price_rise(self) -> None:
        pf = Portfolio(10000.0, leverage=5.0)
        pf.open_short("BTC/USDT", 0.4, 96000.0, 30.72)
        pf.update_prices({"BTC/USDT": 96000.0})
        self.assertFalse(pf.is_liquidatable(0.05))
        # 价格上涨使权益 < 总敞口 × 5%
        trigger_price = pf.cash / (0.4 * 1.05)
        pf.update_prices({"BTC/USDT": trigger_price * 1.001})
        self.assertTrue(pf.is_liquidatable(0.05))


class RiskShortTest(unittest.TestCase):
    def setUp(self) -> None:
        self.risk = RiskManager(RISK)
        self.signal = Signal(symbol="BTC/USDT", action="short", score=80, price=100.0)

    def test_01_plan_short_and_cover(self) -> None:
        pf = Portfolio(10000.0)
        qty, note = self.risk.plan_short(pf, self.signal, 100.0)
        # 单笔上限 50% × 10000 = 5000 → 50 个
        self.assertAlmostEqual(qty, 50.0, places=4)
        self.assertIn("做空", note)
        self.assertTrue(pf.open_short("BTC/USDT", 20.0, 100.0, 1.6))
        self.assertAlmostEqual(self.risk.plan_cover(pf, "BTC/USDT"), 20.0, places=6)
        self.assertEqual(self.risk.plan_cover(pf, "ETH/USDT"), 0.0)

    def test_02_short_stop_loss_and_take_profit(self) -> None:
        pf = Portfolio(10000.0, leverage=1.0)
        pf.open_short("BTC/USDT", 0.1, 100.0, 0.0)
        pf.update_prices({"BTC/USDT": 112.0})       # 涨 12% > 止损 10%
        trig = [t for t in self.risk.check_stops(pf) if t["kind"] == "stop_loss"]
        self.assertEqual(len(trig), 1)
        self.assertEqual(trig[0]["direction"], "short")
        self.assertAlmostEqual(trig[0]["qty"], 0.1, places=6)

        pf2 = Portfolio(10000.0, leverage=1.0)
        pf2.open_short("BTC/USDT", 0.1, 100.0, 0.0)
        pf2.update_prices({"BTC/USDT": 78.0})       # 跌 22% > 止盈 20%
        trig2 = [t for t in self.risk.check_stops(pf2) if t["kind"] == "take_profit"]
        self.assertEqual(len(trig2), 1)
        self.assertEqual(trig2[0]["direction"], "short")

    def test_03_short_trailing_stop(self) -> None:
        risk = RiskManager({**RISK, "stop_loss_pct": 0.9, "take_profit_pct": 0.9,
                            "trailing_stop_pct": 0.10, "trailing_trigger_pct": 0.05})
        pf = Portfolio(10000.0, leverage=1.0)
        pf.open_short("BTC/USDT", 0.1, 100.0, 0.0)
        pf.update_prices({"BTC/USDT": 90.0})        # 最低 90，浮盈 10% ≥ 触发 5%
        self.assertEqual(risk.check_stops(pf), [])
        pf.update_prices({"BTC/USDT": 100.0})       # 从最低点反弹 11.1% > 10%
        trig = [t for t in risk.check_stops(pf) if t["kind"] == "trailing_stop"]
        self.assertEqual(len(trig), 1)
        self.assertEqual(trig[0]["direction"], "short")


class BacktestShortTest(unittest.TestCase):
    def test_01_short_profit_in_backtest(self) -> None:
        # 价格从 100 跌到 80，空头应盈利
        prices = [(100.0, 100.0)] * 6 + [(100.0, 96.0), (96.0, 92.0), (92.0, 88.0),
                                         (88.0, 84.0), (84.0, 82.0), (82.0, 80.0),
                                         (80.0, 80.0), (80.0, 80.0), (80.0, 80.0)]
        prices += [(80.0, 80.0)] * 20
        bars = make_bars(prices)
        engine = BacktestEngine(RISK, FEES, 8760, LEV_CONF)
        res = engine.run(ShortThenCoverStrategy(), {"BTC/USDT": bars}, 100000.0,
                         {"BTC/USDT": "比特币"}, leverage=1.0)
        self.assertTrue(res["ok"])
        sides = [t["side"] for t in res["trades"]]
        self.assertIn("short", sides)
        self.assertIn("cover", sides)
        self.assertGreater(res["final"]["total_asset"], 100000.0)
        cover = [t for t in res["trades"] if t["side"] == "cover"][0]
        self.assertGreater(cover["pnl"], 0.0)
        self.assertEqual(res["final"]["position_count"], 0)

    def test_02_short_stop_loss_in_backtest(self) -> None:
        # 开空后价格大涨，应触发空头止损
        prices = [(100.0, 100.0)] * 6 + [(100.0, 105.0), (105.0, 112.0)]
        prices += [(112.0, 112.0)] * 25
        bars = make_bars(prices)
        risk = {**RISK, "stop_loss_pct": 0.10}
        engine = BacktestEngine(risk, FEES, 8760, LEV_CONF)
        res = engine.run(ShortThenCoverStrategy(), {"BTC/USDT": bars}, 100000.0,
                         {"BTC/USDT": "比特币"}, leverage=1.0)
        self.assertTrue(res["ok"])
        covers = [t for t in res["trades"] if t["side"] == "cover"]
        self.assertTrue(covers)
        self.assertIn("止损", covers[0]["reason"])
        self.assertLess(res["final"]["total_asset"], 100000.0)


class StrategyShortSignalTest(unittest.TestCase):
    def _bars(self):
        closes = [100, 101, 102, 103, 104, 105, 106, 107, 108, 109,
                  120, 130, 140, 150, 160,
                  150, 140, 130, 120, 110, 100, 95, 90, 85, 80, 75, 70, 65, 60, 55,
                  62, 70, 80, 92, 105, 118, 130]
        out = []
        for i, c in enumerate(closes):
            out.append(Bar(ts=1_700_000_000 + i * 3600, open=c, high=c + 0.5,
                           low=c - 0.5, close=c, volume=1000.0))
        return out

    def test_ma_cross_allow_short_emits_short_on_death_cross(self) -> None:
        bars = self._bars()
        params = {"fast": 3, "slow": 8, "trend_ma": 0, "min_gap_pct": 0.0}
        on = get_strategy("ma_cross", {**params, "allow_short": True})
        off = get_strategy("ma_cross", {**params, "allow_short": False})
        actions_on, actions_off = set(), set()
        for i in range(on.warmup, len(bars)):
            sig = on.evaluate("BTC/USDT", bars, None, index=i)
            if sig:
                actions_on.add(sig.action)
            sig2 = off.evaluate("BTC/USDT", bars, None, index=i)
            if sig2:
                actions_off.add(sig2.action)
        self.assertIn("short", actions_on)
        self.assertNotIn("short", actions_off)
        # 持空时遇到金叉应给出平空信号
        cover_sig = None
        for i in range(on.warmup, len(bars)):
            sig = on.evaluate("BTC/USDT", bars,
                              {"qty": -1.0, "direction": "short", "pnl_pct": 0.0},
                              index=i)
            if sig and sig.action == "cover":
                cover_sig = sig
                break
        self.assertIsNotNone(cover_sig)


def _make_app():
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
    return App(cfg)


class AppShortTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="qc-short-")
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

    def test_01_paper_manual_short_and_cover(self) -> None:
        if os.path.exists(cfg_mod.STATE_PATH):
            os.unlink(cfg_mod.STATE_PATH)
        started = self.app.start_session({
            "mode": "semi", "strategy": "ma_cross", "symbols": ["BTC/USDT"],
            "capital": 10000, "leverage": 3,
        })
        self.assertTrue(started["running"])
        for _ in range(40):
            if self.app.engine.quotes:
                break
            time.sleep(0.2)
        self.assertTrue(self.app.engine.quotes, "引擎没有取到行情")

        res = self.app.manual_order({
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.25,
        })
        self.assertIn(res["order"]["status"], ("filled", "partial"))
        state = self.app.state()
        acc = state["account"]
        self.assertEqual(acc["position_count"], 1)
        pos = acc["positions"][0]
        self.assertEqual(pos["direction"], "short")
        self.assertLess(pos["qty"], 0.0)
        self.assertGreater(acc["cash"], 10000.0)
        self.assertAlmostEqual(acc["debt"], 0.0, places=2)
        self.assertGreater(acc["short_value"], 0.0)
        self.assertAlmostEqual(
            acc["total_asset"],
            round(acc["cash"] + acc["frozen_cash"] + acc["market_value"] - acc["debt"], 2),
            places=2)
        # 已有空头时不能再开多
        with self.assertRaises(Exception):
            self.app.manual_order({
                "symbol": "BTC/USDT", "side": "buy", "direction": "long",
                "type": "market", "qty": 0.01,
            })
        # 平空
        res2 = self.app.manual_order({
            "symbol": "BTC/USDT", "side": "buy", "direction": "short",
            "type": "market", "qty": 0.25,
        })
        self.assertIn(res2["order"]["status"], ("filled", "partial"))
        state = self.app.state()
        self.assertEqual(state["account"]["position_count"], 0)
        self.assertAlmostEqual(state["account"]["debt"], 0.0, places=2)
        self.app.stop_session()

    def test_02_backtest_api_accepts_short_strategy(self) -> None:
        res = self.app.run_backtest({
            "strategy": "ma_cross",
            "params": {"fast": 12, "slow": 48, "allow_short": True},
            "symbols": ["BTC/USDT"], "capital": 100000, "days": 400, "leverage": 1,
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["strategy"]["params"]["allow_short"], True)


class ExchangeShortSyncTest(unittest.TestCase):
    class FakeExchange:
        name = "simmarket"
        label = "SimMarket 币交所"
        external = True

        def __init__(self):
            self.account = {
                "cash": 109592.32, "frozen_cash": 0.0, "market_value": -9600.0,
                "long_value": 0.0, "short_value": 9600.0, "gross_value": 9600.0,
                "total_asset": 100000.0 - 7.68, "initial_capital": 100000.0,
                "total_pnl": -7.68, "total_pnl_pct": -0.01,
                "realized_pnl": 0.0, "total_fee": 7.68, "position_count": 1,
                "leverage": 1.0, "debt": 0.0, "total_interest": 0.0,
                "margin_ratio": 1041.0, "available_margin": 96000.0,
                "positions": [{"symbol": "BTC/USDT", "name": "比特币",
                               "direction": "short", "qty": -0.1, "abs_qty": 0.1,
                               "available_qty": 0.1, "frozen_qty": 0.0,
                               "avg_cost": 96000.0, "last": 96000.0,
                               "market_value": -9600.0, "pnl": 0.0, "pnl_pct": 0.0}],
            }

        def get_account(self):
            return dict(self.account)

        def set_leverage(self, lev):
            return {"ok": True, "leverage": lev}

    def test_engine_syncs_short_position(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="qc-short-sync-")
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
            engine = LiveEngine(cfg, source, self.FakeExchange(),
                                get_strategy("ma_cross", {}), ["BTC/USDT"],
                                mode="auto", capital=100000.0)
            state = engine.state()
            self.assertEqual(state["account_source"], "exchange")
            pos = state["account"]["positions"][0]
            self.assertEqual(pos["direction"], "short")
            self.assertAlmostEqual(pos["qty"], -0.1, places=6)
            self.assertAlmostEqual(engine.portfolio.total_asset, 100000.0 - 7.68, places=2)
            self.assertAlmostEqual(engine.portfolio.gross_value, 9600.0, places=2)
            self.assertAlmostEqual(engine.portfolio.position("BTC/USDT").qty, -0.1, places=6)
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
