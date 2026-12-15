"""SimMarket 杠杆（保证金）功能测试。

覆盖：杠杆设置边界、借款买入、权益恒等式、撤单自动还款、卖出还款、
按虚拟时间计息、降杠杆保护、维持保证金强平、老库自动补列。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class LeverageTest(unittest.TestCase):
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
        """权益恒等式：总资产 = 可用 + 冻结 + 持仓市值 - 负债（按分严格相等）。"""
        self.assertAlmostEqual(
            acc["total_asset"],
            round(acc["cash"] + acc["frozen_cash"] + acc["market_value"] - acc["debt"], 2),
            places=2)

    # ------------------------------------------------------------ 设置杠杆
    def test_01_default_is_one_x(self) -> None:
        uid = self.make_user("lev_default")
        acc = self.trading.get_account(uid)
        self.assertEqual(acc["leverage"], 1.0)
        self.assertEqual(acc["debt"], 0.0)
        self.assertAlmostEqual(acc["buying_power"], acc["cash"], places=2)
        self.assertIsNone(acc["margin_ratio"])

    def test_02_set_leverage_bounds(self) -> None:
        uid = self.make_user("lev_bounds")
        for bad in (0.5, 0, -1, config.MAX_LEVERAGE + 0.5, "abc"):
            with self.assertRaises(Exception):
                self.trading.set_leverage(uid, bad)
        res = self.trading.set_leverage(uid, 3)
        self.assertEqual(res["leverage"], 3.0)
        self.assertEqual(self.trading.get_account(uid)["leverage"], 3.0)

    def test_03_one_x_still_cannot_overspend(self) -> None:
        uid = self.make_user("lev_one", cash=10000.0)
        with self.assertRaises(Exception):
            self.trading.place_order(uid, {
                "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.5,
            }, self.market)
        self.assertAlmostEqual(self.trading.get_account(uid)["cash"], 10000.0, places=2)

    # ------------------------------------------------------------ 借款买入
    def test_04_leveraged_buy_borrows_and_keeps_equity(self) -> None:
        uid = self.make_user("lev_buy", cash=10000.0)
        self.trading.set_leverage(uid, 3)

        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.25,
        }, self.market)
        self.assertIn(order["status"], ("filled", "partial"))
        self.assertGreater(order["filled_qty"], 0.24)

        acc = self.trading.get_account(uid)
        self.assertEqual(acc["leverage"], 3.0)
        self.assertGreater(acc["debt"], 0.0, "3 倍杠杆下买 2.4 万名义仓位必须产生借款")
        self.assertAlmostEqual(acc["cash"], 0.0, places=2)
        self.assertGreater(acc["position_count"], 0)
        self.assertIsNotNone(acc["margin_ratio"])
        self.assert_identity(acc)
        # 杠杆不凭空创造权益：总资产仍约等于本金 1 万（只少了手续费和买卖价差）
        self.assertLess(acc["total_asset"], 10000.0)
        self.assertGreater(acc["total_asset"], 9800.0)

    def test_05_margin_check_rejects_too_big_order(self) -> None:
        uid = self.make_user("lev_margin", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        # 名义 24 万 / 3 = 8 万保证金 > 1 万可用，必须拒绝
        with self.assertRaises(Exception) as ctx:
            self.trading.place_order(uid, {
                "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 2.5,
            }, self.market)
        self.assertIn("保证金", str(ctx.exception))
        acc = self.trading.get_account(uid)
        self.assertAlmostEqual(acc["cash"], 10000.0, places=2)
        self.assertEqual(acc["debt"], 0.0)

    def test_06_cancel_limit_buy_releases_and_repays(self) -> None:
        uid = self.make_user("lev_cancel", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        last = self.market.last_price("BTC/USDT")
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "limit",
            "price": round(last * 0.5, 2), "qty": 0.5,
        }, self.market)
        self.assertEqual(order["status"], "pending")

        acc = self.trading.get_account(uid)
        self.assertGreater(acc["frozen_cash"], 0.0)
        self.assertGreater(acc["debt"], 0.0)
        self.assert_identity(acc)

        self.trading.cancel_order(uid, order["id"])
        acc = self.trading.get_account(uid)
        self.assertAlmostEqual(acc["frozen_cash"], 0.0, places=2)
        self.assertAlmostEqual(acc["debt"], 0.0, places=2)
        self.assertAlmostEqual(acc["cash"], 10000.0, places=2)
        self.assert_identity(acc)

    def test_07_sell_repays_debt(self) -> None:
        uid = self.make_user("lev_sell", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.25,
        }, self.market)
        acc = self.trading.get_account(uid)
        qty = acc["positions"][0]["qty"]
        self.assertGreater(acc["debt"], 0.0)

        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "sell", "type": "market", "qty": qty,
        }, self.market)
        acc = self.trading.get_account(uid)
        self.assertEqual(acc["position_count"], 0)
        self.assertAlmostEqual(acc["debt"], 0.0, places=2)
        self.assertGreater(acc["cash"], 0.0)
        self.assert_identity(acc)

    # ------------------------------------------------------------ 计息
    def test_08_interest_accrues_by_virtual_time(self) -> None:
        uid = self.make_user("lev_interest", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "type": "market", "qty": 4.0,
        }, self.market)
        before = self.trading.get_account(uid)
        self.assertGreater(before["debt"], 0.0)
        raw_before = float(db.query_one(
            "SELECT debt FROM accounts WHERE user_id=?", (uid,))["debt"])

        now = self.clock.now()
        self.trading.accrue_interest(now + 86400)          # 虚拟时间过 1 天
        after = self.trading.get_account(uid)
        raw_after = float(db.query_one(
            "SELECT debt, total_interest FROM accounts WHERE user_id=?", (uid,))["debt"])
        expected = raw_before * config.BORROW_RATE_DAILY
        self.assertAlmostEqual(raw_after - raw_before, expected, places=6)
        self.assertAlmostEqual(after["total_interest"], expected, places=2)

        # 同一时刻重复计息不重复收费
        self.trading.accrue_interest(now + 86400)
        self.assertAlmostEqual(self.trading.get_account(uid)["debt"], after["debt"], places=4)

        # 时钟拨回不倒扣利息，只重置基准
        self.trading.accrue_interest(now - 3600)
        self.assertAlmostEqual(self.trading.get_account(uid)["debt"], after["debt"], places=4)

    # ------------------------------------------------------------ 降杠杆保护
    def test_09_lowering_leverage_below_position_is_rejected(self) -> None:
        uid = self.make_user("lev_lower", cash=10000.0)
        self.trading.set_leverage(uid, 5)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.4,
        }, self.market)
        acc = self.trading.get_account(uid)
        self.assertGreater(acc["debt"], 0.0)
        with self.assertRaises(Exception):
            self.trading.set_leverage(uid, 2)
        # 同倍或更高（不超上限）可以
        self.trading.set_leverage(uid, 5)

    # ------------------------------------------------------------ 强平
    def test_10_liquidation_on_maintenance_breach(self) -> None:
        uid = self.make_user("lev_liq", cash=10000.0)
        self.trading.set_leverage(uid, 5)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.4,
        }, self.market)
        acc = self.trading.get_account(uid)
        self.assertGreater(acc["debt"], 0.0)
        qty = acc["positions"][0]["qty"]
        debt = acc["debt"]

        # 价格没跌到维持保证金线：不强平
        self.assertEqual(self.trading.check_liquidations(self.market), [])

        # 把价格打到「权益 = 0.998 × 维持保证金率 × 市值」的位置（刚好跌破强平线，
        # 留一点缓冲避免跳空穿仓；维持线越紧，能给的跳空幅度越小）
        trigger_mv = debt / (1 - config.MAINTENANCE_MARGIN_RATIO)
        self.set_price("BTC/USDT", round(trigger_mv / qty * 0.998, 2))
        results = self.trading.check_liquidations(self.market)
        # 同一价格下其它带杠杆持仓的测试账户也可能一起被强平，这里只核对本账户
        mine = [r for r in results if r["user_id"] == uid]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["debt_left"], 0.0)

        after = self.trading.get_account(uid)
        self.assertEqual(after["position_count"], 0)
        self.assertAlmostEqual(after["debt"], 0.0, places=2)
        self.assertGreater(after["cash"], 0.0)
        self.assert_identity(after)
        # 强平后账户还能继续交易（杠杆保持，可重新设置）
        self.trading.set_leverage(uid, 1)
        self.assertEqual(self.trading.get_account(uid)["leverage"], 1.0)

    # ------------------------------------------------------------ 结算 / 控制台 / 迁移
    def test_11_snapshot_carries_debt(self) -> None:
        uid = self.make_user("lev_snap", cash=10000.0)
        self.trading.set_leverage(uid, 3)
        self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.25,
        }, self.market)
        self.trading.settle(force=True)
        row = db.query_one(
            "SELECT * FROM asset_snapshots WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (uid,))
        self.assertIsNotNone(row)
        self.assertGreater(row["debt"], 0.0)
        self.assertAlmostEqual(
            row["total_asset"],
            round(row["cash"] + row["frozen_cash"] + row["market_value"] - row["debt"], 2),
            places=2)

    def test_12_admin_users_include_leverage(self) -> None:
        from backend.services import admin_service
        uid = self.make_user("lev_admin", cash=10000.0)
        self.trading.set_leverage(uid, 2)
        acc = self.trading.get_account(uid)
        row = [u for u in admin_service.list_users() if u["id"] == uid][0]
        self.assertEqual(row["leverage"], acc["leverage"])
        self.assertEqual(row["debt"], acc["debt"])
        self.assertEqual(row["total_asset"], acc["total_asset"])

    def test_13_old_database_gets_new_columns(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE accounts (user_id INTEGER PRIMARY KEY, cash REAL)")
        conn.execute("CREATE TABLE asset_snapshots (id INTEGER PRIMARY KEY, total_asset REAL)")
        db._ensure_columns(conn)
        acc_cols = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        snap_cols = {row[1] for row in conn.execute("PRAGMA table_info(asset_snapshots)")}
        self.assertTrue({"leverage", "debt", "total_interest", "last_interest_ts"} <= acc_cols)
        self.assertIn("debt", snap_cols)
        db._ensure_columns(conn)          # 幂等：再跑一次不报错
        conn.close()

    # ------------------------------------------------------------ 100 倍
    def test_14_hundred_x_supported_without_instant_liquidation(self) -> None:
        self.assertEqual(config.MAX_LEVERAGE, 100.0)
        self.assertEqual(config.effective_max_leverage(), 100.0)
        uid = self.make_user("lev_100x", cash=10000.0)
        res = self.trading.set_leverage(uid, 100)
        self.assertEqual(res["leverage"], 100.0)
        with self.assertRaises(Exception):
            self.trading.set_leverage(uid, 100.5)

        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 1.0,
        }, self.market)
        self.assertIn(order["status"], ("filled", "partial"))
        acc = self.trading.get_account(uid)
        self.assertEqual(acc["leverage"], 100.0)
        self.assertGreater(acc["debt"], 50000.0)
        # 100 倍满仓初始保证金率约 1%，必须明显高于 0.5% 维持线，不能一开仓就被强平
        self.assertGreater(acc["margin_ratio"], config.MAINTENANCE_MARGIN_RATIO * 100)
        mine = [r for r in self.trading.check_liquidations(self.market)
                if r["user_id"] == uid]
        self.assertEqual(mine, [])

    def test_15_high_maintenance_tightens_effective_cap(self) -> None:
        old = config.MAINTENANCE_MARGIN_RATIO
        try:
            config.MAINTENANCE_MARGIN_RATIO = 0.05     # 维持线 5% → 最多 10 倍
            self.assertEqual(config.effective_max_leverage(), 10.0)
            uid = self.make_user("lev_cap", cash=10000.0)
            with self.assertRaises(Exception):
                self.trading.set_leverage(uid, 11)
            self.assertEqual(self.trading.set_leverage(uid, 10)["leverage"], 10.0)
        finally:
            config.MAINTENANCE_MARGIN_RATIO = old


if __name__ == "__main__":
    unittest.main()
