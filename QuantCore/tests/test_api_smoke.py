"""接口冒烟测试：真的起一个 HTTP 服务，把所有关键链路走一遍。

单元测试证明「函数对不对」，这里证明「装在一起能不能用」——
很多问题（路由写错、JSON 字段名不一致、线程没起来）只有真跑一次才会暴露。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.api.app import App  # noqa: E402
from quantcore.api.server import create_server  # noqa: E402


def test_config() -> dict:
    return {
        "host": "127.0.0.1",
        "port": 0,
        "capital": 100000.0,
        "data": {
            "source": "mock",
            "timeframe": "1h",
            "mock_bar_seconds": 2,
            "mock_history_bars": 400,
        },
        "broker": {"type": "paper"},
        "risk": {"qty_step": 0.0001, "min_notional": 10},
        "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004,
                 "slippage_bps": 4, "spread_bps": 2},
        "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": True},
    }


class ApiSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 冒烟测试会真的开会话、真的落盘。存档路径必须指向临时目录，
        # 否则会把用户自己的 data/state.json 覆盖掉（那是他的账户）。
        cls._tmpdir = tempfile.mkdtemp(prefix="qc-smoke-")
        cls._orig_state_path = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(cls._tmpdir, "state.json")

        cls.app = App(test_config())
        cls.server = create_server(cls.app, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.3)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.app.engine and cls.app.engine.running:
            cls.app.engine.stop("测试结束")
        cls.server.shutdown()
        cls.server.server_close()
        cfg_mod.STATE_PATH = cls._orig_state_path
        for name in os.listdir(cls._tmpdir):
            try:
                os.unlink(os.path.join(cls._tmpdir, name))
            except OSError:
                pass
        os.rmdir(cls._tmpdir)

    # ------------------------------------------------------------ 工具
    def call(self, path: str, payload: dict | None = None, method: str = "GET"):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return {"ok": False, "status": exc.code,
                    "error": json.loads(exc.read().decode("utf-8") or "{}")}

    # ------------------------------------------------------------ 用例
    def test_01_health(self) -> None:
        res = self.call("/api/health")
        self.assertTrue(res["ok"])
        self.assertEqual(res["protocol"], "simmarket-crypto-v1")

    def test_02_universe(self) -> None:
        res = self.call("/api/universe")
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["items"]), 10)
        self.assertIn("/", res["items"][0]["symbol"])

    def test_03_strategies_and_catalog(self) -> None:
        res = self.call("/api/strategies")
        self.assertTrue(res["ok"])
        keys = [item["key"] for item in res["items"]]
        self.assertIn("ma_cross", keys)
        cat = self.call("/api/strategies/catalog")
        self.assertIn("indicators", cat)
        self.assertIn("rsi", [i["key"] for i in cat["indicators"]])

    def test_04_klines_and_depth(self) -> None:
        res = self.call("/api/klines?symbol=BTC%2FUSDT&limit=80")
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["items"]), 50)
        bar = res["items"][-1]
        self.assertIn("close", bar)

        depth = self.call("/api/depth?symbol=BTC%2FUSDT")
        self.assertTrue(depth["ok"])
        self.assertTrue(depth["bids"] and depth["asks"])
        self.assertLess(depth["bids"][0]["price"], depth["asks"][0]["price"])

    def test_05_backtest(self) -> None:
        res = self.call("/api/backtest", {
            "strategy": "ma_cross", "symbols": [], "capital": 100000, "days": 300,
        }, "POST")
        self.assertTrue(res["ok"])
        self.assertGreater(res["bars_used"], 100)
        self.assertIn("metrics", res)
        self.assertIn("equity_curve", res)

    def test_06_custom_strategy_crud(self) -> None:
        payload = {
            "name": "冒烟测试策略",
            "entry": {"logic": "and", "rules": [
                {"left": {"kind": "indicator", "name": "price", "params": {}},
                 "op": ">", "right": {"kind": "value", "value": 0}},
            ]},
            "exit": {"logic": "or", "rules": [
                {"left": {"kind": "indicator", "name": "price", "params": {}},
                 "op": "<", "right": {"kind": "value", "value": 0}},
            ]},
        }
        created = self.call("/api/strategies/custom/create", payload, "POST")
        self.assertTrue(created["ok"])
        key = created["item"]["key"]

        bad = self.call("/api/strategies/custom/create",
                        {"name": "", "entry": {"logic": "and", "rules": []},
                         "exit": {"logic": "or", "rules": []}}, "POST")
        self.assertFalse(bad["ok"])

        bt = self.call("/api/backtest", {"strategy": key, "days": 200}, "POST")
        self.assertTrue(bt["ok"])
        self.assertEqual(bt["strategy"]["name"], "冒烟测试策略")

        deleted = self.call("/api/strategies/custom/delete", {"key": key}, "POST")
        self.assertTrue(deleted["ok"])

    def test_07_session_and_manual_order(self) -> None:
        started = self.call("/api/session/start", {
            "mode": "auto", "strategy": "ma_cross", "capital": 50000,
            "symbols": ["BTC/USDT"],
        }, "POST")
        self.assertTrue(started["running"])

        # 等一轮 tick，让报价和盘口就绪
        for _ in range(20):
            time.sleep(0.4)
            state = self.call("/api/state")
            if state.get("quotes"):
                break
        self.assertTrue(state["quotes"])

        order = self.call("/api/orders/place", {
            "symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": 0.01,
        }, "POST")
        self.assertTrue(order["ok"])
        self.assertIn(order["order"]["status"], ("filled", "cancelled", "submitted", "partial"))

        # 市价单在深度足够时应该成交，并体现在持仓里
        for _ in range(10):
            time.sleep(0.3)
            state = self.call("/api/state")
            if state["account"]["fill_count"] > 0:
                break
        self.assertGreater(state["account"]["fill_count"], 0)
        self.assertGreater(state["account"]["market_value"], 0)

        stopped = self.call("/api/session/stop", {}, "POST")
        self.assertTrue(stopped["ok"])

    def test_08_not_found(self) -> None:
        res = self.call("/api/nope")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("status"), 404)


if __name__ == "__main__":
    unittest.main()
