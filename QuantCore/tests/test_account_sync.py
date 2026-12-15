"""账户对账测试：量化平台的资产必须和控制台「用户与资金」是同一个数。

守的故障：量化平台自己记一套账（Portfolio，从配置的初始资金起算），
控制台看的是交易所账户的账本。两套账各记各的，数字永远对不上，
而且会越差越多（实测差到「本地 57,916 个 DOGE / 交易所 112,796 个」）。

修法：接入币交所时账户以交易所为准 —— 每次读 /api/account 覆盖本地账本，
界面上的数字直接用交易所返回的字段，不再自己算一遍。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.core.portfolio import Portfolio  # noqa: E402
from quantcore.data.mock_source import MockSource  # noqa: E402
from quantcore.engine.live import LiveEngine  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402

TEST_CFG = {
    "capital": 100000.0,
    "data": {"source": "mock", "timeframe": "1h",
             "mock_bar_seconds": 6, "mock_history_bars": 200},
    "broker": {"type": "simmarket"},
    "risk": {"qty_step": 0.0001, "min_notional": 10},
    "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004,
             "slippage_bps": 4, "spread_bps": 2},
    "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
}

# 交易所 /api/account 的真实返回形状（字段与 SimMarket 一一对应）
EXCHANGE_ACCOUNT = {
    "cash": 48378.25,
    "frozen_cash": 120.50,
    "market_value": 46638.93,
    "total_asset": 95137.68,
    "initial_capital": 100000.0,
    "total_pnl": -4862.32,
    "total_pnl_pct": -4.86,
    "realized_pnl": -5000.0,
    "total_fee": 40.0072,
    "position_count": 1,
    "updated_at": "2026-12-14 15:40:00",
    "positions": [{
        "symbol": "DOGE/USDT", "name": "狗狗币", "qty": 112796.0914,
        "available_qty": 112796.0914, "frozen_qty": 0.0,
        "avg_cost": 0.43972295, "last": 0.41348,
        "market_value": 46638.93, "pnl": -2985.0, "pnl_pct": -6.02,
    }],
}


class FakeExchange:
    """最小的交易所通道替身：只实现账户查询。"""

    name = "simmarket"
    label = "SimMarket 币交所"
    external = True

    def __init__(self, account=None, fail=False):
        self._account = account if account is not None else EXCHANGE_ACCOUNT
        self.fail = fail
        self.calls = 0

    def get_account(self) -> dict:
        self.calls += 1
        if self.fail:
            raise RuntimeError("连接不上交易所")
        return dict(self._account)


class AccountSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="qc-sync-")
        cls._orig_state_path = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(cls.tmpdir, "state.json")
        cls.source = MockSource(bar_seconds=6, history_bars=200,
                                timeframe_seconds=3600)
        cls.source.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        cfg_mod.STATE_PATH = cls._orig_state_path
        for name in os.listdir(cls.tmpdir):
            try:
                os.unlink(os.path.join(cls.tmpdir, name))
            except OSError:
                pass
        os.rmdir(cls.tmpdir)

    def setUp(self) -> None:
        if os.path.exists(cfg_mod.STATE_PATH):
            os.unlink(cfg_mod.STATE_PATH)

    def make_engine(self, broker) -> LiveEngine:
        return LiveEngine(TEST_CFG, self.source, broker,
                          get_strategy("ma_cross", {}), ["BTC/USDT"],
                          mode="auto", capital=100000.0)

    # ------------------------------------------------------------ 账本
    def test_01_apply_account_replaces_ledger(self) -> None:
        pf = Portfolio(100000.0)
        pf.buy("BTC/USDT", 0.5, 40000.0, 16.0, "比特币", 1)
        pf.update_prices({"BTC/USDT": 50000.0})

        self.assertTrue(pf.apply_account(EXCHANGE_ACCOUNT))

        self.assertAlmostEqual(pf.cash, 48378.25, places=6)
        self.assertAlmostEqual(pf.frozen_cash, 120.50, places=6)
        self.assertAlmostEqual(pf.initial_capital, 100000.0, places=6)
        # 交易所没有的币必须清掉
        self.assertIsNone(pf.position("BTC/USDT"))
        pos = pf.position("DOGE/USDT")
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos.qty, 112796.0914, places=4)
        self.assertAlmostEqual(pos.avg_cost, 0.43972295, places=6)

    def test_02_total_asset_includes_frozen(self) -> None:
        pf = Portfolio(1000.0)
        pf.frozen_cash = 200.0
        self.assertAlmostEqual(pf.total_asset, 1200.0, places=6)
        self.assertAlmostEqual(pf.snapshot()["frozen_cash"], 200.0, places=2)

    def test_03_apply_account_keeps_peak(self) -> None:
        """交易所不给 peak，本地记过的最高价不能被对账冲掉（移动止损要用）。"""
        pf = Portfolio(100000.0)
        pf.buy("DOGE/USDT", 1000.0, 0.30, 0.0)
        pf.update_prices({"DOGE/USDT": 0.55})       # 持仓期最高价 0.55
        pf.apply_account(EXCHANGE_ACCOUNT)
        self.assertAlmostEqual(pf.position("DOGE/USDT").peak, 0.55, places=6)

    def test_04_bad_account_is_rejected(self) -> None:
        pf = Portfolio(100000.0)
        self.assertFalse(pf.apply_account({}))
        self.assertFalse(pf.apply_account({"cash": "坏数据"}))
        self.assertFalse(pf.apply_account(None))
        self.assertAlmostEqual(pf.cash, 100000.0, places=6)

    # ------------------------------------------------------------ 引擎
    def test_05_state_uses_exchange_numbers(self) -> None:
        """界面上的总资产/可用/冻结/持仓市值，必须一字不差等于交易所返回的。"""
        broker = FakeExchange()
        engine = self.make_engine(broker)
        state = engine.state()

        self.assertEqual(state["account_source"], "exchange")
        acc = state["account"]
        for key in ("cash", "frozen_cash", "market_value", "total_asset",
                    "total_pnl", "total_pnl_pct", "initial_capital",
                    "realized_pnl", "total_fee", "position_count"):
            self.assertEqual(acc[key], EXCHANGE_ACCOUNT[key], f"{key} 不一致")
        # 持仓也要是交易所的持仓
        self.assertEqual(len(acc["positions"]), 1)
        self.assertEqual(acc["positions"][0]["symbol"], "DOGE/USDT")
        # 本地统计字段不能丢（界面要显示「成交 N 笔」）
        self.assertIn("fill_count", acc)
        self.assertIn("trade_count", acc)

    def test_06_local_ledger_follows_exchange(self) -> None:
        broker = FakeExchange()
        engine = self.make_engine(broker)
        engine.state()
        self.assertAlmostEqual(engine.portfolio.cash, 48378.25, places=6)
        self.assertAlmostEqual(engine.portfolio.total_asset, 95137.68, places=2)
        self.assertIsNotNone(engine.portfolio.position("DOGE/USDT"))

    def test_07_sync_is_cached(self) -> None:
        """1 秒内重复取状态不必重复打接口（前端 1.8 秒轮询一次）。"""
        broker = FakeExchange()
        engine = self.make_engine(broker)
        engine.state()
        first = broker.calls
        engine.state()
        self.assertEqual(broker.calls, first)

    def test_08_failure_falls_back_to_local(self) -> None:
        """交易所连不上时不能崩，退回本地账本，并标成 local。"""
        broker = FakeExchange(fail=True)
        engine = self.make_engine(broker)
        state = engine.state()
        self.assertEqual(state["account_source"], "local")
        self.assertAlmostEqual(state["account"]["cash"], 100000.0, places=2)

    def test_09_paper_broker_never_syncs(self) -> None:
        """纸面通道没有外部账户，不能去拉接口。"""
        class PaperLike:
            name = "paper"
            label = "本地订单簿撮合"
            external = False

        engine = self.make_engine(PaperLike())
        state = engine.state()
        self.assertEqual(state["account_source"], "local")
        self.assertAlmostEqual(state["account"]["cash"], 100000.0, places=2)


if __name__ == "__main__":
    unittest.main()
