"""QuantCore 市场情绪接口测试：交易所直读、本地回退、纸面持仓多空比、路由注册。"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore.api.app import App  # noqa: E402
from quantcore.core.portfolio import Portfolio  # noqa: E402
from quantcore.data.simmarket_source import SimMarketSource  # noqa: E402


def make_app(source: str = "mock") -> App:
    cfg = {
        "host": "127.0.0.1", "port": 0, "capital": 10000.0,
        "data": {"source": source, "timeframe": "1h",
                 "mock_bar_seconds": 6, "mock_history_bars": 400},
        "broker": {"type": "paper"},
        "risk": {"qty_step": 0.0001, "min_notional": 10},
        "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004, "slippage_bps": 4},
        "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
        "leverage": {"default": 1.0, "max": 100.0,
                     "borrow_rate_daily": 0.0005, "maintenance_ratio": 0.005},
    }
    return App(cfg)


class FakeClock:
    def now(self):
        return 1_700_000_000


class FakeEngine:
    def __init__(self):
        self.clock = FakeClock()
        self.portfolio = Portfolio(100000.0, leverage=1.0)
        self.portfolio.buy("BTC/USDT", 0.1, 96000.0, 7.68)
        self.portfolio.open_short("ETH/USDT", 2.0, 3400.0, 5.44)


class SentimentTest(unittest.TestCase):
    def test_01_local_fallback_has_all_three_metrics(self) -> None:
        app = make_app("mock")
        try:
            data = app.sentiment()
            self.assertTrue(data["ok"])
            self.assertEqual(data["source"], "local")
            ad = data["advance_decline"]
            self.assertEqual(ad["total"], 16)
            self.assertEqual(ad["up"] + ad["down"] + ad["flat"], 16)
            self.assertGreaterEqual(ad["up_ratio"], 0.0)
            self.assertLessEqual(ad["up_ratio"], 100.0)
            fg = data["fear_greed"]
            self.assertGreaterEqual(fg["index"], 0)
            self.assertLessEqual(fg["index"], 100)
            for key in ("momentum", "breadth", "volatility"):
                self.assertIn(key, fg["components"])
            self.assertIn("label", fg)
            ls = data["long_short"]
            self.assertIn("ratio", ls)
            self.assertIn("long_value", ls)
            self.assertIn("short_value", ls)
        finally:
            app.source.close()

    def test_02_local_long_short_ratio_from_paper_portfolio(self) -> None:
        app = make_app("mock")
        try:
            app.engine = FakeEngine()
            data = app.sentiment()
            ls = data["long_short"]
            self.assertAlmostEqual(ls["long_value"], 0.1 * 96000.0, places=2)
            self.assertAlmostEqual(ls["short_value"], 2.0 * 3400.0, places=2)
            self.assertAlmostEqual(ls["ratio"],
                                   round(ls["long_value"] / ls["short_value"], 3), places=3)
            self.assertEqual(ls["long_positions"], 1)
            self.assertEqual(ls["short_positions"], 1)
            self.assertAlmostEqual(ls["long_pct"] + ls["short_pct"], 100.0, places=1)
        finally:
            app.source.close()

    def test_03_exchange_source_is_used_when_available(self) -> None:
        app = make_app("mock")
        exchange_payload = {
            "ok": True, "ts": 1, "updated_at": "2026-12-15 08:00:00",
            "symbol_count": 16,
            "advance_decline": {"up": 10, "down": 6, "flat": 0, "total": 16,
                                "up_ratio": 62.5, "avg_change_pct": 1.2},
            "long_short": {"ratio": 1.85, "long_value": 185000.0, "short_value": 100000.0,
                           "long_pct": 64.9, "short_pct": 35.1,
                           "long_positions": 5, "short_positions": 3,
                           "long_accounts": 4, "short_accounts": 2},
            "fear_greed": {"index": 63, "label": "贪婪",
                           "components": {"momentum": 56, "breadth": 62.5,
                                          "volatility": 55, "rsi": 60}},
        }

        class StubSource:
            def sentiment(self):
                return dict(exchange_payload)

        old_source = app.source
        try:
            app.source = StubSource()
            data = app.sentiment()
            self.assertEqual(data["source"], "exchange")
            self.assertEqual(data["fear_greed"]["index"], 63)
            self.assertAlmostEqual(data["long_short"]["ratio"], 1.85)
            self.assertEqual(data["advance_decline"]["up"], 10)
        finally:
            app.source = old_source
            old_source.close()

    def test_04_exchange_failure_falls_back_to_local_with_note(self) -> None:
        app = make_app("mock")

        class BrokenSource:
            def sentiment(self):
                raise RuntimeError("connection refused")

            def list_symbols(self):
                return old_source.list_symbols()

        old_source = app.source
        try:
            app.source = BrokenSource()
            data = app.sentiment()
            self.assertEqual(data["source"], "local")
            self.assertIn("退回本地", data["note"])
            self.assertEqual(data["advance_decline"]["total"], 16)
        finally:
            app.source = old_source
            old_source.close()

    def test_05_simmarket_source_sentiment_method(self) -> None:
        src = object.__new__(SimMarketSource)

        class FakeClient:
            def get(self, path):
                assert path == "/api/market/sentiment"
                return {"ok": True, "sentiment": {"ok": True, "fear_greed": {"index": 50}}}

        src.client = FakeClient()
        info = src.sentiment()
        self.assertEqual(info["fear_greed"]["index"], 50)

    def test_06_http_route_registered(self) -> None:
        from quantcore.api import server
        patterns = [r[1].pattern for r in server.ROUTES]
        self.assertTrue(any("market/sentiment" in p for p in patterns))
        self.assertTrue(hasattr(server.ApiHandler, "_h_market_sentiment"))


if __name__ == "__main__":
    unittest.main()
