"""账户持久化测试：重启之后钱不能没了。

这一组测试守的是一个很具体的故障：
以前引擎每次停止都会把账户写进 data/state.json，但**没有任何代码读它**，
于是重启一次就回到「10 万本金、空仓、净值曲线从零开始」——
用户看到的就是「金额被重置了」。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.brokers.paper_broker import PaperBroker  # noqa: E402
from quantcore.core.portfolio import Portfolio  # noqa: E402
from quantcore.data.mock_source import MockSource  # noqa: E402
from quantcore.engine import state_store  # noqa: E402
from quantcore.engine.live import LiveEngine  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402

TEST_CFG = {
    "capital": 100000.0,
    "data": {"source": "mock", "timeframe": "1h",
             "mock_bar_seconds": 6, "mock_history_bars": 200},
    "broker": {"type": "paper"},
    "risk": {"qty_step": 0.0001, "min_notional": 10},
    "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004,
             "slippage_bps": 4, "spread_bps": 2},
    "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
}


class StatePersistTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="qc-state-")
        cls._orig_state_path = cfg_mod.STATE_PATH
        # 关键：测试绝不能碰用户真实的 data/state.json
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

    # ------------------------------------------------------------ 工具
    def make_engine(self, capital: float = 100000.0) -> LiveEngine:
        broker = PaperBroker(lambda sym: self.source.get_quote(sym),
                             {"taker_rate": 0.0008, "maker_rate": 0.0004,
                              "spread_bps": 2, "depth_levels": 6})
        return LiveEngine(TEST_CFG, self.source, broker,
                          get_strategy("ma_cross", {}), ["BTC/USDT"],
                          mode="auto", capital=capital)

    # ------------------------------------------------------------ 用例
    def test_01_portfolio_round_trip(self) -> None:
        pf = Portfolio(100000.0)
        pf.buy("BTC/USDT", 0.1, 50000.0, 4.0)
        pf.update_prices({"BTC/USDT": 55000.0})

        back = Portfolio.from_state(pf.to_state())
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back.cash, pf.cash, places=6)
        self.assertAlmostEqual(back.initial_capital, pf.initial_capital, places=6)
        self.assertAlmostEqual(back.total_fee, pf.total_fee, places=6)
        self.assertAlmostEqual(back.market_value, pf.market_value, places=6)
        pos = back.position("BTC/USDT")
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos.qty, 0.1, places=8)
        self.assertAlmostEqual(pos.avg_cost, pf.position("BTC/USDT").avg_cost, places=6)

    def test_02_broken_state_is_rejected(self) -> None:
        self.assertIsNone(Portfolio.from_state({}))
        self.assertIsNone(Portfolio.from_state({"initial_capital": 0, "cash": 1}))
        self.assertIsNone(Portfolio.from_state({"initial_capital": 1e5, "cash": "坏数据"}))
        self.assertIsNone(Portfolio.from_state(None))

    def test_03_state_store_is_atomic(self) -> None:
        self.assertTrue(state_store.save({"account": {"cash": 1, "initial_capital": 1}}))
        loaded = state_store.load()
        self.assertEqual(loaded["account"]["cash"], 1)
        self.assertEqual(loaded["version"], state_store.STATE_VERSION)
        # 坏文件不能让 load 抛异常
        with open(cfg_mod.STATE_PATH, "w", encoding="utf-8") as fh:
            fh.write("{不是 json")
        self.assertIsNone(state_store.load())

    def test_04_engine_restores_after_restart(self) -> None:
        """核心用例：买一笔、落盘、新建引擎（= 重启），钱和持仓都得在。"""
        engine = self.make_engine(100000.0)
        self.assertFalse(engine.restored)

        engine.portfolio.buy("BTC/USDT", 0.5, 40000.0, 16.0, "比特币", 1)
        engine.equity = [{"ts": 1, "total": engine.portfolio.total_asset,
                          "cash": engine.portfolio.cash,
                          "market_value": engine.portfolio.market_value}]
        engine._save_state()

        expected_cash = engine.portfolio.cash
        expected_qty = engine.portfolio.position("BTC/USDT").qty

        reborn = self.make_engine(100000.0)
        self.assertTrue(reborn.restored)
        self.assertAlmostEqual(reborn.portfolio.cash, expected_cash, places=6)
        self.assertAlmostEqual(reborn.portfolio.position("BTC/USDT").qty,
                               expected_qty, places=8)
        self.assertEqual(len(reborn.equity), 1)
        # 总资产 = 现金 + 持仓市值，恢复后必须自洽
        pos = reborn.portfolio.position("BTC/USDT")
        self.assertAlmostEqual(reborn.portfolio.total_asset,
                               reborn.portfolio.cash + pos.qty * pos.last, places=4)

    def test_05_changed_capital_starts_fresh(self) -> None:
        """改本金 = 重新开户，不能拿旧账套新户。"""
        engine = self.make_engine(100000.0)
        engine.portfolio.buy("BTC/USDT", 0.5, 40000.0, 16.0)
        engine._save_state()

        reborn = self.make_engine(200000.0)
        self.assertFalse(reborn.restored)
        self.assertAlmostEqual(reborn.portfolio.cash, 200000.0, places=6)
        self.assertIsNone(reborn.portfolio.position("BTC/USDT"))

    def test_06_saved_file_is_readable_json(self) -> None:
        engine = self.make_engine()
        engine._save_state()
        with open(cfg_mod.STATE_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self.assertIn("account", raw)
        self.assertIn("saved_at", raw)
        self.assertGreater(raw["account"]["initial_capital"], 0)


if __name__ == "__main__":
    unittest.main()
