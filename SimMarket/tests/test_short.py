"""SimMarket 做多做空（双向持仓）测试。

覆盖：开空、杠杆开空保证金校验、多空冲突拦截、平空盈亏、限价开空与撤单、
空头强平、委托/成交带方向、老库补 direction 列。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class ShortTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        os.unlink(tmp.name)
        cls.db_path = tmp.name
        config.DB_PATH = cls.db_path
        config.SEED_KLINES = 120
        db._CONN = None

        from backend.clock import ExchangeClock
        from backend.market import MarketEngine
        from backend.runtime import RT
        from backend.services import account_service, trading_service

        cls.trading = trading_service
        cls.account_service = account_service
        db.init_db()
        cls.clock = ExchangeClock()
        cls.market = MarketEngine(cls.clock)
        RT.clock = cls.clock
        RT.market = cls.market

    @classmethod
    def tearDownClass(cls) -> None:
        if db._CONN is not None:
            db._CONN.close()
            db._CONN = None
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    # ------------------------------------------------------------ 工具
    def make_user(self, username: str, cash: float = 10000.0) -> int:
        res = self.account_service.register(username, "tester123", username)
        uid = res["user"]["id"]
        db.execute("UPDATE accounts SET cash=?, initial_capital=? WHERE user_id=?",
                   (cash, cash, uid))
        return uid

    def set_price(self, symbol: str, price: float) -> None:
        self.market._state[symbol]["last"] = price
        db.execute("UPDATE symbols SET last_price=? WHERE symbol=?", (price, symbol))

    def assert_identity(self, acc: dict) -> None:
        self.assertAlmostEqual(
            acc["total_asset"],
            round(acc["cash"] + acc["frozen_cash"] + acc["market_value"] - acc["debt"], 2),
            places=2)

    # ------------------------------------------------------------ 开空
    def test_01_open_short_market(self) -> None:
        uid = self.make_user("short_basic")
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.1,
        }, self.market)
        self.assertIn(order["status"], ("filled", "partial"))
        self.assertEqual(order["direction"], "short")
        self.assertGreater(order["filled_qty"], 0.09)

        acc = self.trading.get_account(uid)
        self.assertEqual(acc["position_count"], 1)
        pos = acc["positions"][0]
        self.assertEqual(pos["direction"], "short")
        self.assertLess(pos["qty"], 0.0)
        self.assertAlmostEqual(pos["abs_qty"], pos["qty"] * -1, places=8)
        self.assertLess(pos["market_value"], 0.0)
        self.assertGreater(acc["short_value"], 0.0)
        self.assertEqual(acc["long_value"], 0.0)
        self.assertAlmostEqual(acc["gross_value"], acc["short_value"], places=2)
        self.assertAlmostEqual(acc["market_value"], -acc["short_value"], places=2)
        self.assertEqual(acc["debt"], 0.0, "开空不借 USDT，不应产生负债")
        self.assertGreater(acc["cash"], 10000.0, "开空卖出回款应计入可用现金")
        # 权益只少了手续费和买卖价差
        self.assertLess(acc["total_asset"], 10000.0)
        self.assertGreater(acc["total_asset"], 9800.0)
        self.assertIsNotNone(acc["margin_ratio"])
        self.assert_identity(acc)

    def test_02_short_margin_with_leverage(self) -> None:
        uid = self.make_user("short_lev", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        before = self.trading.get_account(uid)

        # 名义约 2.4 万 / 3 = 8 千保证金 ≤ 1 万
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.25,
        }, self.market)
        self.assertIn(order["status"], ("filled", "partial"))
        acc = self.trading.get_account(uid)
        self.assertLess(acc["positions"][0]["qty"], -0.24)
        self.assertGreater(acc["cash"], 30000.0)
        self.assertGreater(acc["margin_ratio"], config.MAINTENANCE_MARGIN_RATIO * 100)
        self.assert_identity(acc)
        # 开空后可用保证金变少
        self.assertLess(acc["available_margin"], before["available_margin"])

        # 名义约 4.8 万 / 3 = 1.6 万 > 可用保证金，必须拒绝
        with self.assertRaises(Exception) as ctx:
            self.trading.place_order(uid, {
                "symbol": "BTC/USDT", "side": "sell", "direction": "short",
                "type": "market", "qty": 0.5,
            }, self.market)
        self.assertIn("保证金", str(ctx.exception))

    def test_03_conflicts_and_over_cover_rejected(self) -> None:
        uid = self.make_user("short_conflict", cash=10000.0)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "direction": "long",
            "type": "market", "qty": 0.01,
        }, self.market)
        with self.assertRaises(Exception) as ctx:
            self.trading.place_order(uid, {
                "symbol": "BTC/USDT", "side": "sell", "direction": "short",
                "type": "market", "qty": 0.01,
            }, self.market)
        self.assertIn("平多", str(ctx.exception))

        uid2 = self.make_user("short_over_cover", cash=10000.0)
        self.trading.place_order(uid2, {
            "symbol": "ETH/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.5,
        }, self.market)
        with self.assertRaises(Exception) as ctx:
            self.trading.place_order(uid2, {
                "symbol": "ETH/USDT", "side": "buy", "direction": "short",
                "type": "market", "qty": 1.0,
            }, self.market)
        self.assertIn("可平空数量不足", str(ctx.exception))

        uid3 = self.make_user("short_none", cash=10000.0)
        with self.assertRaises(Exception):
            self.trading.place_order(uid3, {
                "symbol": "ETH/USDT", "side": "buy", "direction": "short",
                "type": "market", "qty": 0.1,
            }, self.market)

    def test_04_cover_short_realizes_profit(self) -> None:
        uid = self.make_user("short_profit", cash=10000.0)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.1,
        }, self.market)
        acc = self.trading.get_account(uid)
        pos = acc["positions"][0]
        avg_cost = pos["avg_cost"]
        # 价格跌 20% 后平空 → 空头盈利
        self.set_price("BTC/USDT", round(avg_cost * 0.8, 2))
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "direction": "short",
            "type": "market", "qty": 0.1,
        }, self.market)
        self.assertIn(order["status"], ("filled", "partial"))
        after = self.trading.get_account(uid)
        self.assertEqual(after["position_count"], 0)
        self.assertGreater(after["realized_pnl"], 0.0)
        self.assertGreater(after["total_asset"], 10000.0)
        self.assertGreater(after["cash"], 10000.0)
        self.assertAlmostEqual(after["debt"], 0.0, places=2)
        self.assert_identity(after)

    # ------------------------------------------------------------ 限价开空 / 撤单
    def test_05_limit_short_pending_and_cancel(self) -> None:
        uid = self.make_user("short_limit", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        before = self.trading.get_account(uid)
        last = self.market.last_price("BTC/USDT")
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "limit", "price": round(last * 1.2, 2), "qty": 0.25,
        }, self.market)
        self.assertEqual(order["status"], "pending")
        acc = self.trading.get_account(uid)
        self.assertAlmostEqual(acc["frozen_cash"], 0.0, places=2)
        self.assertEqual(acc["position_count"], 0)
        # 挂单占用保证金 → 可买额度下降
        self.assertLess(acc["buying_power"], before["buying_power"])

        self.trading.cancel_order(uid, order["id"])
        acc = self.trading.get_account(uid)
        self.assertAlmostEqual(acc["buying_power"], before["buying_power"], places=2)
        self.assertEqual(acc["position_count"], 0)
        self.assert_identity(acc)

    # ------------------------------------------------------------ 空头强平
    def test_06_short_liquidation_on_price_rise(self) -> None:
        uid = self.make_user("short_liq", cash=10000.0)
        self.trading.set_leverage(uid, 5)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.4,
        }, self.market)
        acc = self.trading.get_account(uid)
        pos = acc["positions"][0]
        q = abs(pos["qty"])
        cash = acc["cash"]
        # 价格没动时不该强平
        mine = [r for r in self.trading.check_liquidations(self.market)
                if r["user_id"] == uid]
        self.assertEqual(mine, [])
        # 触发价：权益 C - q*P < q*P*维持线 → P > C / (q * (1+m))
        m = config.MAINTENANCE_MARGIN_RATIO
        trigger_price = cash / (q * (1 + m))
        self.set_price("BTC/USDT", round(trigger_price * 1.0005, 2))
        results = self.trading.check_liquidations(self.market)
        mine = [r for r in results if r["user_id"] == uid]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["closed"], 1)
        self.assertEqual(mine[0]["debt_left"], 0.0)
        after = self.trading.get_account(uid)
        self.assertEqual(after["position_count"], 0)
        self.assertAlmostEqual(after["debt"], 0.0, places=2)
        self.assertGreaterEqual(after["cash"], 0.0)
        self.assert_identity(after)
        audit = db.query_one(
            "SELECT * FROM audit_logs WHERE action='强制平仓' ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(audit)
        self.assertIn(f"user={uid}", audit["detail"])

    def test_07_orders_and_trades_carry_direction(self) -> None:
        uid = self.make_user("short_flow", cash=10000.0)
        self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 0.5,
        }, self.market)
        orders = self.trading.list_orders(uid, 10)
        self.assertTrue(orders)
        self.assertEqual(orders[0]["direction"], "short")
        trades = self.trading.list_trades(uid, 10)
        self.assertTrue(trades)
        self.assertEqual(trades[0]["direction"], "short")
        self.assertEqual(trades[0]["side"], "sell")

    def test_08_old_orders_table_gets_direction_column(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, side TEXT)")
        db._ensure_columns(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
        self.assertIn("direction", cols)
        conn.close()


if __name__ == "__main__":
    unittest.main()
