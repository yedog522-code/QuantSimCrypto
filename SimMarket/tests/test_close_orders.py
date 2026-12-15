"""平仓挂单（尤其是平空）回归测试。

守的故障（2026-12-15 截图）：
    [SimMarket] 行情推进出错：空头持仓记录丢失，无法平空
    ……每 2 秒刷一次，无限循环

根因：
    1) 平空挂单（buy + short）只冻结现金、不冻结空头持仓，同一空头可以挂出
       多张平仓单；其中一张成交后，其余挂单就成了「无仓可平」的孤儿单。
    2) tick_orders 撞上孤儿单时抛异常 → 整个事务回滚 → 挂单还在 → 下个 tick
       继续报错，还会连累后面的强平与结算检查。

覆盖：平空挂单冻结持仓、重复平空被拒、撤单释放冻结、平空成交释放冻结并结算盈亏、
历史孤儿单自动撤销并释放冻结、平仓数量超过持仓时回滚并撤单。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class CloseOrderTest(unittest.TestCase):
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
    def make_user(self, username: str, cash: float = 200000.0) -> int:
        res = self.account_service.register(username, "tester123", username)
        uid = res["user"]["id"]
        db.execute("UPDATE accounts SET cash=?, initial_capital=? WHERE user_id=?",
                   (cash, cash, uid))
        return uid

    def set_price(self, symbol: str, price: float) -> None:
        self.market._state[symbol]["last"] = price
        db.execute("UPDATE symbols SET last_price=? WHERE symbol=?", (price, symbol))

    def position_row(self, uid: int, symbol: str):
        return db.query_one(
            "SELECT * FROM positions WHERE user_id=? AND symbol=?", (uid, symbol))

    def assert_identity(self, acc: dict) -> None:
        self.assertAlmostEqual(
            acc["total_asset"],
            round(acc["cash"] + acc["frozen_cash"] + acc["market_value"] - acc["debt"], 2),
            places=2)

    def open_short(self, uid: int, symbol: str, qty: float) -> None:
        order = self.trading.place_order(uid, {
            "symbol": symbol, "side": "sell", "direction": "short",
            "type": "market", "qty": qty,
        }, self.market)
        self.assertEqual(order["status"], "filled")

    # ------------------------------------------------------------ 冻结 / 重复平空
    def test_01_short_cover_limit_freezes_position_and_blocks_duplicate(self) -> None:
        uid = self.make_user("cover_freeze")
        self.open_short(uid, "ETH/USDT", 1.0)
        last = self.market.last_price("ETH/USDT")

        order = self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "direction": "short",
            "type": "limit", "price": round(last * 0.5, 2), "qty": 1.0,
        }, self.market)
        self.assertEqual(order["status"], "pending")

        acc = self.trading.get_account(uid)
        pos = acc["positions"][0]
        self.assertAlmostEqual(pos["qty"], -1.0, places=6)
        self.assertAlmostEqual(pos["frozen_qty"], 1.0, places=6)
        self.assertAlmostEqual(pos["available_qty"], 0.0, places=6)
        self.assertGreater(acc["frozen_cash"], 0.0)
        self.assert_identity(acc)

        # 同一空头已被挂单冻结，不能再挂第二张平空单（否则成交时就是孤儿单）
        with self.assertRaises(Exception) as ctx:
            self.trading.place_order(uid, {
                "symbol": "ETH/USDT", "side": "buy", "direction": "short",
                "type": "limit", "price": round(last * 0.5, 2), "qty": 0.1,
            }, self.market)
        self.assertIn("可平空数量不足", str(ctx.exception))

        # 撤单：现金冻结与持仓冻结都要释放
        self.trading.cancel_order(uid, order["id"])
        acc2 = self.trading.get_account(uid)
        pos2 = acc2["positions"][0]
        self.assertAlmostEqual(pos2["frozen_qty"], 0.0, places=6)
        self.assertAlmostEqual(pos2["available_qty"], 1.0, places=6)
        self.assertAlmostEqual(acc2["frozen_cash"], 0.0, places=2)
        self.assert_identity(acc2)

    # ------------------------------------------------------------ 平空挂单成交
    def test_02_short_cover_limit_fills_and_releases_frozen(self) -> None:
        uid = self.make_user("cover_fill")
        self.open_short(uid, "ETH/USDT", 1.0)
        last = self.market.last_price("ETH/USDT")
        limit = round(last * 0.8, 2)
        order = self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "direction": "short",
            "type": "limit", "price": limit, "qty": 1.0,
        }, self.market)
        self.assertEqual(order["status"], "pending")
        self.assertAlmostEqual(self.position_row(uid, "ETH/USDT")["frozen_qty"], 1.0,
                               places=6)

        # 价格跌到限价下方：卖一价 <= 限价 → 挂单成交
        self.set_price("ETH/USDT", round(limit * 0.8, 2))
        self.trading.tick_orders(self.market)

        fresh = self.trading.list_orders(uid, 5)[0]
        self.assertEqual(fresh["id"], order["id"])
        self.assertEqual(fresh["status"], "filled")
        acc = self.trading.get_account(uid)
        self.assertEqual(acc["position_count"], 0)
        self.assertAlmostEqual(acc["frozen_cash"], 0.0, places=2)
        row = self.position_row(uid, "ETH/USDT")
        self.assertAlmostEqual(row["qty"], 0.0, places=8)
        self.assertAlmostEqual(row["frozen_qty"], 0.0, places=8)
        self.assertGreater(acc["realized_pnl"], 0.0, "低位买回平空应盈利")
        self.assert_identity(acc)

    # ------------------------------------------------------------ 历史孤儿单
    def test_03_legacy_orphan_cover_order_auto_cancelled(self) -> None:
        """旧版本遗留的孤儿平空单：持仓已平掉，挂单还挂着 → 自动撤销并释放冻结。"""
        uid = self.make_user("cover_orphan")
        self.open_short(uid, "ETH/USDT", 1.0)
        last = self.market.last_price("ETH/USDT")
        orphan = self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "direction": "short",
            "type": "limit", "price": round(last * 0.5, 2), "qty": 1.0,
        }, self.market)
        self.assertEqual(orphan["status"], "pending")

        # 模拟旧数据：平空挂单没冻结持仓，于是同一空头又被市价平掉
        db.execute("UPDATE positions SET frozen_qty=0 WHERE user_id=? AND symbol=?",
                   (uid, "ETH/USDT"))
        close = self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "direction": "short",
            "type": "market", "qty": 1.0,
        }, self.market)
        self.assertEqual(close["status"], "filled")
        self.assertEqual(self.trading.get_account(uid)["position_count"], 0)
        frozen_before = self.trading.get_account(uid)["frozen_cash"]
        self.assertGreater(frozen_before, 0.0, "孤儿单还冻着现金")

        # 行情推进（无论价格有没有到限价）都不能抛错
        self.trading.tick_orders(self.market)
        self.trading.tick_orders(self.market)

        rows = {r["id"]: r for r in self.trading.list_orders(uid, 10)}
        self.assertEqual(rows[orphan["id"]]["status"], "cancelled")
        self.assertIn("持仓已不存在", rows[orphan["id"]]["reject_reason"])
        acc = self.trading.get_account(uid)
        self.assertAlmostEqual(acc["frozen_cash"], 0.0, places=2)
        self.assertEqual(acc["position_count"], 0)
        self.assert_identity(acc)

    def test_04_legacy_orphan_long_close_order_auto_cancelled(self) -> None:
        """对称场景：多头持仓没了、平多挂单还挂着 → 同样自动撤销。"""
        uid = self.make_user("long_orphan")
        self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "buy", "direction": "long",
            "type": "market", "qty": 1.0,
        }, self.market)
        last = self.market.last_price("ETH/USDT")
        orphan = self.trading.place_order(uid, {
            "symbol": "ETH/USDT", "side": "sell", "direction": "long",
            "type": "limit", "price": round(last * 1.5, 2), "qty": 1.0,
        }, self.market)
        self.assertEqual(orphan["status"], "pending")
        # 模拟旧数据：持仓已被别的方式平掉，只留下挂单
        db.execute("UPDATE positions SET qty=0, frozen_qty=0 WHERE user_id=? AND symbol=?",
                   (uid, "ETH/USDT"))

        self.trading.tick_orders(self.market)

        fresh = [r for r in self.trading.list_orders(uid, 10)
                 if r["id"] == orphan["id"]][0]
        self.assertEqual(fresh["status"], "cancelled")
        self.assertIn("持仓已不存在", fresh["reject_reason"])
        self.assertAlmostEqual(self.position_row(uid, "ETH/USDT")["frozen_qty"], 0.0,
                               places=8)

    def test_05_cover_qty_exceeds_position_rolls_back_and_cancels(self) -> None:
        """遗留挂单数量大于现有持仓：结算校验失败 → 回滚 → 自动撤单，仓位与账目不变。"""
        uid = self.make_user("cover_excess")
        self.open_short(uid, "ETH/USDT", 0.5)
        last = self.market.last_price("ETH/USDT")
        limit = round(last * 0.8, 2)
        # 直接写库模拟旧版本留下的「数量超出持仓、且没冻结持仓」的平空挂单
        # （现金冻结照旧：旧版本下单时就会冻现金）
        order_id = db.execute(
            "INSERT INTO orders(user_id, symbol, side, direction, type, price, qty,"
            " filled_qty, avg_fill_price, filled_amount, fee, status, reject_reason,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,0,0,0,0,'pending','',?,?)",
            (uid, "ETH/USDT", "buy", "short", "limit", limit, 1.0,
             db.now_str(), db.now_str()))
        frozen = round(limit * (1 + config.TAKER_FEE) * 1.0, 8)
        db.execute(
            "UPDATE accounts SET cash = cash - ?, frozen_cash = frozen_cash + ?"
            " WHERE user_id = ?", (frozen, frozen, uid))
        before = self.trading.get_account(uid)

        self.set_price("ETH/USDT", round(limit * 0.8, 2))
        self.trading.tick_orders(self.market)   # 不能抛错

        fresh = [r for r in self.trading.list_orders(uid, 10) if r["id"] == order_id][0]
        self.assertEqual(fresh["status"], "cancelled")
        self.assertIn("可平空数量不足", fresh["reject_reason"])
        after = self.trading.get_account(uid)
        pos = after["positions"][0]
        self.assertAlmostEqual(pos["qty"], -0.5, places=6)
        self.assertAlmostEqual(pos["frozen_qty"], 0.0, places=6)
        # 撤单只把冻结的现金退回可用，总资产不变
        self.assertAlmostEqual(after["cash"],
                               before["cash"] + before["frozen_cash"], places=2)
        self.assertAlmostEqual(after["frozen_cash"], 0.0, places=2)
        self.assertEqual(after["position_count"], 1)


if __name__ == "__main__":
    unittest.main()
