"""市场情绪指标测试：涨跌家数、多空持仓比、恐慌贪婪指数（全部真实数据计算）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class SentimentTest(unittest.TestCase):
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
        from backend.services import account_service, sentiment_service, trading_service

        cls.sentiment = sentiment_service
        cls.account = account_service
        cls.trading = trading_service
        db.init_db()
        cls.clock = ExchangeClock()
        RT.clock = cls.clock
        cls.market = MarketEngine(cls.clock)
        RT.market = cls.market

        cls.uid_long = cls._make_user("suser_long", "pass123456", "多头用户")
        cls.uid_short = cls._make_user("suser_short", "pass123456", "空头用户")

    @classmethod
    def _make_user(cls, username: str, password: str, name: str) -> int:
        res = cls.account.register(username, password, name)
        uid = res["user"]["id"]
        db.execute("UPDATE accounts SET cash=100000, initial_capital=100000 WHERE user_id=?",
                   (uid,))
        return uid

    @classmethod
    def tearDownClass(cls) -> None:
        if db._CONN is not None:
            db._CONN.close()
            db._CONN = None
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    def test_01_no_positions_ratio_is_none(self) -> None:
        data = self.sentiment.compute(self.market)
        ls = data["long_short"]
        self.assertIsNone(ls["ratio"])
        self.assertEqual(ls["long_positions"], 0)
        self.assertEqual(ls["short_positions"], 0)
        self.assertIsNone(ls["long_pct"])
        self.assertIsNone(ls["short_pct"])

    def test_02_advance_decline_counts_all_symbols(self) -> None:
        data = self.sentiment.compute(self.market)
        ad = data["advance_decline"]
        self.assertEqual(ad["total"], 16)
        self.assertEqual(ad["up"] + ad["down"] + ad["flat"], 16)
        symbols = self.market.symbols()
        expected_up = sum(1 for s in symbols if s["change_pct"] > 0)
        expected_down = sum(1 for s in symbols if s["change_pct"] < 0)
        self.assertEqual(ad["up"], expected_up)
        self.assertEqual(ad["down"], expected_down)
        self.assertGreaterEqual(ad["up_ratio"], 0.0)
        self.assertLessEqual(ad["up_ratio"], 100.0)

    def test_03_long_short_ratio_uses_real_positions(self) -> None:
        # 真实下单：一个用户做多 BTC，一个用户做空 ETH
        o1 = self.trading.place_order(self.uid_long, {
            "symbol": "BTC/USDT", "side": "buy", "direction": "long",
            "type": "market", "qty": 0.1,
        }, self.market)
        o2 = self.trading.place_order(self.uid_short, {
            "symbol": "ETH/USDT", "side": "sell", "direction": "short",
            "type": "market", "qty": 2.0,
        }, self.market)
        self.assertIn(o1["status"], ("filled", "partial"))
        self.assertIn(o2["status"], ("filled", "partial"))

        data = self.sentiment.compute(self.market)
        ls = data["long_short"]
        self.assertGreater(ls["long_value"], 0.0)
        self.assertGreater(ls["short_value"], 0.0)
        self.assertEqual(ls["long_positions"], 1)
        self.assertEqual(ls["short_positions"], 1)
        self.assertEqual(ls["long_accounts"], 1)
        self.assertEqual(ls["short_accounts"], 1)
        self.assertAlmostEqual(ls["ratio"],
                               round(ls["long_value"] / ls["short_value"], 3), places=3)
        self.assertAlmostEqual(ls["long_pct"] + ls["short_pct"], 100.0, places=1)

    def test_04_fear_greed_moves_with_market_direction(self) -> None:
        data = self.sentiment.compute(self.market)
        fg = data["fear_greed"]
        self.assertGreaterEqual(fg["index"], 0)
        self.assertLessEqual(fg["index"], 100)
        for key in ("momentum", "breadth", "volatility", "rsi"):
            self.assertIn(key, fg["components"])
            self.assertGreaterEqual(fg["components"][key], 0.0)
            self.assertLessEqual(fg["components"][key], 100.0)

        # 把全市场基准价调低 5%（等价于全市场上涨 5%）→ 情绪应更贪婪
        originals = {}
        for sym, state in self.market._state.items():
            originals[sym] = state["prev_close"]
            state["prev_close"] = state["last"] / 1.05
        up_data = self.sentiment.compute(self.market)
        up_fg = up_data["fear_greed"]
        self.assertEqual(up_data["advance_decline"]["up"], 16)
        self.assertEqual(up_data["advance_decline"]["down"], 0)
        self.assertGreater(up_fg["index"], fg["index"] + 10)
        self.assertIn(up_fg["label"], ("贪婪", "极度贪婪", "中性"))

        # 反过来全市场下跌 5% → 情绪应更恐慌
        for sym, state in self.market._state.items():
            state["prev_close"] = state["last"] / 0.95
        down_data = self.sentiment.compute(self.market)
        down_fg = down_data["fear_greed"]
        self.assertEqual(down_data["advance_decline"]["down"], 16)
        self.assertLess(down_fg["index"], fg["index"] - 10)
        self.assertIn(down_fg["label"], ("极度恐慌", "恐慌", "中性"))

        for sym, state in self.market._state.items():
            state["prev_close"] = originals[sym]

    def test_05_http_route_exposes_sentiment(self) -> None:
        from backend.api.routes import router

        status, payload = router.dispatch("GET", "/api/market/sentiment", {}, {}, {})
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        sent = payload["sentiment"]
        for key in ("advance_decline", "long_short", "fear_greed", "updated_at"):
            self.assertIn(key, sent)
        self.assertIn("ratio", sent["long_short"])
        self.assertIn("index", sent["fear_greed"])


if __name__ == "__main__":
    unittest.main()
