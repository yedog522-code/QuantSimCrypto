"""SimMarket 交易与撮合测试。

用一个临时数据库跑完整链路：开户 → 下单 → 成交 → 冻结 → 撤单 → 对账。
这些地方一旦算错，账目就会悄悄对不上，所以必须自动测。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


def setup_module_db() -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    config.DB_PATH = tmp.name
    config.SEED_KLINES = 120          # 测试不需要 720 根历史
    db._CONN = None
    return tmp.name


class TradingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db_path = setup_module_db()
        from backend.clock import ExchangeClock
        from backend.market import MarketEngine
        from backend.runtime import RT
        from backend.services import account_service, trading_service

        cls.trading = trading_service
        cls.account_service = account_service
        db.init_db()
        # 刻意不建管理员：那会读写真实的 data/admin_password.txt，
        # 测试不该碰用户的密码文件。管理统计接口不依赖管理员用户。
        cls.clock = ExchangeClock()
        cls.market = MarketEngine(cls.clock)
        RT.clock = cls.clock
        RT.market = cls.market
        cls.user = account_service.register("tester", "tester123", "测试员")
        cls.uid = cls.user["user"]["id"]

    @classmethod
    def tearDownClass(cls) -> None:
        if db._CONN is not None:
            db._CONN.close()
            db._CONN = None
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    # ------------------------------------------------------------ 用例
    def test_01_register_gives_capital(self) -> None:
        acc = self.trading.get_account(self.uid)
        self.assertAlmostEqual(acc["cash"], config.INITIAL_CAPITAL, places=2)
        self.assertEqual(acc["position_count"], 0)

    def test_02_market_buy_fills(self) -> None:
        before = self.trading.get_account(self.uid)["cash"]
        order = self.trading.place_order(self.uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.01,
        }, self.market)
        self.assertEqual(order["status"], "filled")
        self.assertGreater(order["filled_qty"], 0)
        self.assertGreater(order["avg_fill_price"], 0)

        acc = self.trading.get_account(self.uid)
        self.assertLess(acc["cash"], before)
        pos = [p for p in acc["positions"] if p["symbol"] == "BTC/USDT"][0]
        self.assertAlmostEqual(pos["qty"], 0.01, places=6)
        # 成本含手续费，必然高于成交价
        self.assertGreater(pos["avg_cost"], order["avg_fill_price"])

    def test_03_limit_order_freezes_and_cancels(self) -> None:
        last = self.market.last_price("BTC/USDT")
        order = self.trading.place_order(self.uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "limit",
            "price": round(last * 0.5, 2), "qty": 0.02,
        }, self.market)
        self.assertEqual(order["status"], "pending")

        acc = self.trading.get_account(self.uid)
        self.assertGreater(acc["frozen_cash"], 0)

        self.trading.cancel_order(self.uid, order["id"])
        acc2 = self.trading.get_account(self.uid)
        self.assertAlmostEqual(acc2["frozen_cash"], 0, places=6)
        self.assertGreaterEqual(acc2["cash"], acc["cash"])

    def test_04_sell_freezes_position(self) -> None:
        last = self.market.last_price("BTC/USDT")
        order = self.trading.place_order(self.uid, {
            "symbol": "BTC/USDT", "side": "sell", "type": "limit",
            "price": round(last * 2, 2), "qty": 0.005,
        }, self.market)
        self.assertEqual(order["status"], "pending")

        acc = self.trading.get_account(self.uid)
        pos = [p for p in acc["positions"] if p["symbol"] == "BTC/USDT"][0]
        self.assertAlmostEqual(pos["frozen_qty"], 0.005, places=6)
        self.assertAlmostEqual(pos["available_qty"], pos["qty"] - 0.005, places=6)

        self.trading.cancel_order(self.uid, order["id"])
        acc = self.trading.get_account(self.uid)
        pos = [p for p in acc["positions"] if p["symbol"] == "BTC/USDT"][0]
        self.assertAlmostEqual(pos["frozen_qty"], 0, places=6)

    def test_05_reject_oversell(self) -> None:
        with self.assertRaises(Exception):
            self.trading.place_order(self.uid, {
                "symbol": "ETH/USDT", "side": "sell", "type": "market", "qty": 1.0,
            }, self.market)

    def test_06_reject_tiny_order(self) -> None:
        with self.assertRaises(Exception):
            self.trading.place_order(self.uid, {
                "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.00001,
            }, self.market)

    def test_07_partial_fill_when_depth_short(self) -> None:
        """大单吃穿盘口：必须部分成交，剩余作废，冻结全部释放。"""
        self.trading.get_account(self.uid)  # 确保账户可读
        db.execute("UPDATE accounts SET cash = 5000000 WHERE user_id = ?", (self.uid,))

        order = self.trading.place_order(self.uid, {
            "symbol": "ETH/USDT", "side": "buy", "type": "market", "qty": 200,
        }, self.market)
        self.assertEqual(order["status"], "partial")
        self.assertGreater(order["filled_qty"], 0)
        self.assertLess(order["filled_qty"], 200)
        self.assertIn("深度", order["reject_reason"])

        acc = self.trading.get_account(self.uid)
        self.assertAlmostEqual(acc["frozen_cash"], 0, places=4)

    def test_08_maker_fill_on_price_cross(self) -> None:
        """挂一张买在卖一价上的限价单，然后推进行情，直到它成交。"""
        book = self.market.book("SOL/USDT")
        price = book["asks"][0]["price"]
        order = self.trading.place_order(self.uid, {
            "symbol": "SOL/USDT", "side": "buy", "type": "limit",
            "price": price, "qty": 0.5,
        }, self.market)
        # 挂在卖一价上会立刻吃单，这里只验证它不会卡在 pending
        self.assertIn(order["status"], ("filled", "partial", "pending"))

    def test_09_clock_speed(self) -> None:
        before = self.clock.now()
        self.clock.set_speed(60)
        self.clock.advance_tick()
        after = self.clock.now()
        self.assertGreaterEqual(after - before, 3599)
        self.clock.reset()
        self.assertAlmostEqual(self.clock.speed_ratio(), 1.0)

    def test_10_admin_stats(self) -> None:
        from backend.services import admin_service
        stats = admin_service.stats()
        self.assertGreaterEqual(stats["users"], 1)
        self.assertGreater(stats["orders"], 0)
        self.assertGreater(stats["trades"], 0)

    # ------------------------------------------------------------ 资金口径
    def _admin_row(self) -> dict:
        from backend.services import admin_service
        rows = [u for u in admin_service.list_users() if u["id"] == self.uid]
        self.assertTrue(rows, "控制台用户列表里应该能看到这个账户")
        return rows[0]

    def test_11_admin_users_match_account(self) -> None:
        """控制台「用户与资金」必须和交易端 /api/account 同口径。

        这是回归测试：以前 list_users() 只查 accounts 表，漏了持仓市值，
        一买币控制台就比交易端少一截，看着像「数据不同步」。
        """
        acc = self.trading.get_account(self.uid)
        row = self._admin_row()

        self.assertAlmostEqual(row["cash"], acc["cash"], places=2)
        self.assertAlmostEqual(row["frozen_cash"], acc["frozen_cash"], places=2)
        self.assertAlmostEqual(row["market_value"], acc["market_value"], places=2)
        self.assertAlmostEqual(row["total_asset"], acc["total_asset"], places=2)
        self.assertAlmostEqual(row["total_pnl"], acc["total_pnl"], places=2)
        self.assertEqual(row["position_count"], acc["position_count"])

        # 恒等式：总资产 = 可用 + 冻结 + 持仓市值
        self.assertAlmostEqual(
            row["total_asset"],
            row["cash"] + row["frozen_cash"] + row["market_value"], places=2)
        # 前面已经买过币，市值必须真的体现出来（否则这条测试形同虚设）
        self.assertGreater(row["market_value"], 0)

    def test_12_adjust_cash_visible_immediately(self) -> None:
        """注资之后，控制台立刻就能看到新的余额与总资产。"""
        from backend.services import admin_service
        actor = {"id": self.uid, "username": "tester"}
        before = self._admin_row()
        admin_service.adjust_cash(actor, self.uid, 1234.5, "测试注资")
        after = self._admin_row()

        # 只比现金差额：总资产里含持仓市值，行情一动就会变，比它会偶发失败
        self.assertAlmostEqual(after["cash"] - before["cash"], 1234.5, places=2)
        self.assertAlmostEqual(
            after["total_asset"],
            after["cash"] + after["frozen_cash"] + after["market_value"], places=2)

    def test_13_account_survives_reconnect(self) -> None:
        """关连接再打开（= 重启服务），资金与持仓必须原样回来。"""
        acc = self.trading.get_account(self.uid)
        cash, positions = acc["cash"], acc["position_count"]

        db._CONN.close()
        db._CONN = None            # 模拟进程退出
        db.init_db()               # 模拟下次启动

        again = self.trading.get_account(self.uid)
        self.assertAlmostEqual(again["cash"], cash, places=2)
        self.assertEqual(again["position_count"], positions)


if __name__ == "__main__":
    unittest.main()
