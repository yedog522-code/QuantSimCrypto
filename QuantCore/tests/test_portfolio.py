"""账户账本单元测试。

账本是整个系统最容易出静默错误的地方：差一分钱没人看得出来，
但「回测赚 20%、实盘亏 5%」往往就是这里算错了。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore.core.portfolio import Portfolio  # noqa: E402


class PortfolioTest(unittest.TestCase):
    def test_buy_then_sell_profit(self) -> None:
        pf = Portfolio(10000.0)
        self.assertTrue(pf.buy("BTC/USDT", 0.1, 50000.0, 4.0))
        self.assertAlmostEqual(pf.cash, 10000.0 - 5000.0 - 4.0, places=6)

        pos = pf.position("BTC/USDT")
        self.assertAlmostEqual(pos.qty, 0.1)
        # 成本含手续费摊薄
        self.assertAlmostEqual(pos.avg_cost, (5000.0 + 4.0) / 0.1, places=6)

        pf.update_prices({"BTC/USDT": 55000.0})
        self.assertAlmostEqual(pos.pnl, 0.1 * 55000.0 - (5000.0 + 4.0), places=6)

        self.assertTrue(pf.sell("BTC/USDT", 0.1, 55000.0, 4.4))
        self.assertIsNone(pf.position("BTC/USDT"))
        self.assertAlmostEqual(pf.realized_pnl, (55000.0 - 50040.0) * 0.1 - 4.4, places=6)
        self.assertAlmostEqual(pf.cash, 10000.0 - 5004.0 + 5500.0 - 4.4, places=6)

    def test_partial_sell_keeps_remaining(self) -> None:
        pf = Portfolio(10000.0)
        pf.buy("ETH/USDT", 2.0, 1000.0, 1.0)
        pf.sell("ETH/USDT", 0.5, 1100.0, 0.5)
        pos = pf.position("ETH/USDT")
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos.qty, 1.5)
        # 成本价不因部分卖出而改变
        self.assertAlmostEqual(pos.avg_cost, (2000.0 + 1.0) / 2.0, places=6)

    def test_reject_insufficient_cash(self) -> None:
        pf = Portfolio(1000.0)
        self.assertFalse(pf.buy("BTC/USDT", 1.0, 50000.0, 10.0))
        self.assertAlmostEqual(pf.cash, 1000.0)

    def test_reject_sell_without_position(self) -> None:
        pf = Portfolio(1000.0)
        self.assertFalse(pf.sell("BTC/USDT", 0.1, 50000.0, 1.0))

    def test_sell_more_than_held_is_clamped(self) -> None:
        pf = Portfolio(10000.0)
        pf.buy("SOL/USDT", 5.0, 100.0, 0.5)
        pf.sell("SOL/USDT", 99.0, 120.0, 0.5)
        self.assertIsNone(pf.position("SOL/USDT"))
        self.assertEqual(pf.trade_count, 2)

    def test_snapshot_fields(self) -> None:
        pf = Portfolio(10000.0)
        pf.buy("BTC/USDT", 0.01, 50000.0, 0.4)
        pf.update_prices({"BTC/USDT": 52000.0})
        snap = pf.snapshot()
        self.assertEqual(snap["position_count"], 1)
        self.assertAlmostEqual(snap["total_asset"], snap["cash"] + snap["market_value"], places=2)
        self.assertIn("total_pnl_pct", snap)


if __name__ == "__main__":
    unittest.main()
