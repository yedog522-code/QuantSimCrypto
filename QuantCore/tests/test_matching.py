"""撮合引擎单元测试。

重点验证三件事：
    1. 盘口形状合理（买价低于卖价，逐档变宽）
    2. 大单会逐档吃穿，成交均价劣于最优价（这是真实的滑点）
    3. 限价单没吃完会留下剩余，市价单吃不完就作废
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore.core.matching import MatchingEngine  # noqa: E402
from quantcore.core.models import Quote  # noqa: E402

FEES = {
    "taker_rate": 0.0008,
    "maker_rate": 0.0004,
    "spread_bps": 2,
    "depth_levels": 6,
    "depth_notional": 30000,
}


def quote(last: float = 100.0, ts: int = 1000) -> Quote:
    return Quote(symbol="BTC/USDT", last=last, ts=ts,
                 bid=last * 0.9999, ask=last * 1.0001)


class MatchingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.matcher = MatchingEngine(FEES)

    def test_book_shape(self) -> None:
        book = self.matcher.book(quote(100.0))
        self.assertEqual(len(book.bids), 6)
        self.assertEqual(len(book.asks), 6)
        self.assertLess(book.best_bid, book.best_ask)
        # 卖档从低到高，买档从高到低
        self.assertLess(book.asks[0].price, book.asks[-1].price)
        self.assertGreater(book.bids[0].price, book.bids[-1].price)
        self.assertGreater(book.spread_bps, 0)

    def test_market_buy_within_depth(self) -> None:
        """小额市价买入应该一次吃在第一档，均价接近卖一。"""
        q = quote(100.0)
        book = self.matcher.book(q)
        qty = book.asks[0].qty * 0.5
        result = self.matcher.match("BTC/USDT", "buy", qty, q, "market")
        self.assertGreater(result["filled"], 0)
        self.assertEqual(result["remaining"], 0)
        self.assertAlmostEqual(result["fills"][0]["price"], book.asks[0].price, places=6)

    def test_large_order_walks_the_book(self) -> None:
        """吃掉几档之后，均价必须高于卖一价 —— 这就是滑点。"""
        q = quote(100.0)
        book = self.matcher.book(q)
        qty = sum(level.qty for level in book.asks) * 0.9
        result = self.matcher.match("BTC/USDT", "buy", qty, q, "market")
        self.assertGreater(len(result["fills"]), 1)
        prices = [f["price"] for f in result["fills"]]
        self.assertEqual(prices, sorted(prices))          # 越吃越贵
        self.assertGreater(prices[-1], prices[0])
        self.assertGreater(result["remaining"], 0)        # 深度不够，剩一部分

    def test_limit_order_partial_and_rest(self) -> None:
        """限价买在卖一价上：只能吃掉卖一，剩下等价格回来。"""
        q = quote(100.0)
        book = self.matcher.book(q)
        limit = book.asks[0].price
        qty = book.asks[0].qty * 3
        result = self.matcher.match("BTC/USDT", "buy", qty, q, "limit", limit)
        self.assertGreater(result["filled"], 0)
        self.assertGreater(result["remaining"], 0)
        self.assertIn("挂单", result["reason"])

    def test_limit_far_below_never_fills(self) -> None:
        q = quote(100.0)
        result = self.matcher.match("BTC/USDT", "buy", 1.0, q, "limit", 90.0)
        self.assertEqual(result["filled"], 0)
        self.assertEqual(result["remaining"], 1.0)

    def test_sell_uses_bid_side(self) -> None:
        q = quote(100.0)
        book = self.matcher.book(q)
        result = self.matcher.match("BTC/USDT", "sell", book.bids[0].qty * 0.5, q, "market")
        self.assertGreater(result["filled"], 0)
        self.assertLessEqual(result["fills"][0]["price"], book.best_bid + 1e-9)

    def test_fee_difference(self) -> None:
        self.assertAlmostEqual(self.matcher.fee(1000, "taker"), 0.8, places=8)
        self.assertAlmostEqual(self.matcher.fee(1000, "maker"), 0.4, places=8)

    def test_deterministic(self) -> None:
        """同一份行情撮合两次，结果必须完全一致，否则回测无法复现。"""
        q = quote(123.45, ts=999)
        a = self.matcher.match("BTC/USDT", "buy", 0.5, q, "market")
        b = self.matcher.match("BTC/USDT", "buy", 0.5, q, "market")
        self.assertEqual(a["fills"], b["fills"])


if __name__ == "__main__":
    unittest.main()
