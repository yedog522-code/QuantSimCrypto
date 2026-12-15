"""优化版行情 / 交易服务的回归。

覆盖三件原版里会出错的事：
    1. 一次跨过数小时时，补出来的空桶 K 线要写进数据库
    2. 重置周期基准不能在握着行情锁时写库，否则会和「事务里读盘口」卡住
    3. 优化版下单仍然按原规则成交
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class OptimizedMarketTest(unittest.TestCase):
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
        from backend.market_optimized import MarketEngine
        from backend.runtime import RT
        from backend.services import account_service
        from backend.services import trading_service_optimized as trading

        cls.trading = trading
        cls.account_service = account_service
        db.init_db()
        cls.clock = ExchangeClock()
        RT.clock = cls.clock
        cls.market = MarketEngine(cls.clock)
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

    def setUp(self) -> None:
        self.clock.set_speed(0)
        self.market.set_paused(False)

    def test_gap_fillers_are_persisted(self) -> None:
        symbol = "BTC/USDT"
        bars = self.market._klines[symbol]
        self.assertGreaterEqual(len(bars), 6)
        keep_ts = bars[-6]["ts"]
        removed = [b["ts"] for b in bars[-5:]]
        del bars[-5:]
        db.execute("DELETE FROM klines WHERE symbol = ? AND ts > ?", (symbol, keep_ts))

        self.assertTrue(self.market.tick(force=True))

        mem_ts = {b["ts"] for b in self.market.klines(symbol, 30)}
        for ts in removed:
            self.assertIn(ts, mem_ts)
        rows = db.query_all(
            "SELECT ts, open, high, low, close, volume FROM klines"
            " WHERE symbol = ? AND ts > ? ORDER BY ts",
            (symbol, keep_ts))
        by_ts = {row["ts"]: row for row in rows}
        current = removed[-1]
        for ts in removed:
            self.assertIn(ts, by_ts)
        for ts in removed[:-1]:
            row = by_ts[ts]
            self.assertEqual(row["open"], row["high"])
            self.assertEqual(row["high"], row["low"])
            self.assertEqual(row["low"], row["close"])
            self.assertEqual(row["volume"], 0)
        self.assertIn(current, by_ts)

    def test_reset_baseline_matches_memory_and_db(self) -> None:
        self.assertTrue(self.market.tick(force=True))
        symbol = "ETH/USDT"
        before = self.market.last_price(symbol)
        self.assertGreater(self.market._state[symbol]["volume"], 0)

        count = self.market.reset_period_baseline()
        self.assertEqual(count, len(self.market._state))

        state = self.market._state[symbol]
        self.assertEqual(state["last"], before)
        self.assertEqual(state["prev_close"], before)
        self.assertEqual(state["open"], before)
        self.assertEqual(state["high"], before)
        self.assertEqual(state["low"], before)
        self.assertEqual(state["volume"], 0.0)

        row = db.query_one("SELECT * FROM symbols WHERE symbol = ?", (symbol,))
        self.assertAlmostEqual(row["last_price"], before, places=8)
        self.assertAlmostEqual(row["prev_close"], before, places=8)
        self.assertEqual(row["volume"], 0)

    def test_quotes_bid_ask_match_book(self) -> None:
        quote = self.market.quotes(["SOL/USDT"])[0]
        book = self.market.book("SOL/USDT")
        self.assertEqual(quote["last"], book["last"])
        self.assertEqual(quote["bid"], book["best_bid"])
        self.assertEqual(quote["ask"], book["best_ask"])
        self.assertEqual(quote["bid"], book["bids"][0]["price"])
        self.assertEqual(quote["ask"], book["asks"][0]["price"])

    def test_reset_does_not_deadlock_with_book_inside_transaction(self) -> None:
        done: list[str] = []

        def hold_db_and_read_book() -> None:
            with db.tx() as conn:
                conn.execute("SELECT 1")
                self.market.book("BTC/USDT")
                time.sleep(0.2)
            done.append("book")

        def reset() -> None:
            time.sleep(0.05)
            self.market.reset_period_baseline()
            done.append("reset")

        reader = threading.Thread(target=hold_db_and_read_book, daemon=True)
        writer = threading.Thread(target=reset, daemon=True)
        reader.start()
        writer.start()
        reader.join(3)
        writer.join(3)
        self.assertFalse(reader.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertCountEqual(done, ["book", "reset"])

    def test_market_buy_still_fills(self) -> None:
        user = self.account_service.register("opt_user", "tester123", "优化")
        uid = user["user"]["id"]
        order = self.trading.place_order(uid, {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.01,
        }, self.market)
        self.assertEqual(order["status"], "filled")
        self.assertGreater(order["filled_qty"], 0)
        acc = self.trading.get_account(uid)
        pos = [p for p in acc["positions"] if p["symbol"] == "BTC/USDT"][0]
        self.assertAlmostEqual(pos["qty"], 0.01, places=6)
        self.assertGreater(pos["avg_cost"], order["avg_fill_price"])

    def test_high_speed_still_moves_price(self) -> None:
        self.clock.set_speed(60)
        before = self.market.last_price("BTC/USDT")
        for _ in range(4):
            self.assertTrue(self.market.tick(force=True))
        after = self.market.last_price("BTC/USDT")
        self.assertNotAlmostEqual(before, after, places=4)
        self.clock.set_speed(0)
