"""代码质量回归测试：覆盖本轮重构中修复的边界问题与缺陷。

这些用例不测「新功能」，只守住那些容易被重构改坏、或原来就悄悄算错的点：
    1. 数值兜底：inf / nan 不能把 int() 转换炸掉
    2. 配置保存：--config 指定的文件不能被默认 config.json 覆盖
    3. 绩效统计：平空（cover）也要算进已平仓交易
    4. 规则策略：非法参数类型/数值返回 RuleError 而不是 AttributeError
    5. 接口防护：超大请求体返回 413
    6. 半自动确认：校验失败时待确认单不能凭空消失
    7. 数据源：CSV 脏数据容错与高低点修正
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.api.app import App  # noqa: E402
from quantcore.api.server import MAX_BODY_BYTES, ApiHandler  # noqa: E402
from quantcore.brokers.paper_broker import PaperBroker  # noqa: E402
from quantcore.core.portfolio import Portfolio  # noqa: E402
from quantcore.data.csv_source import CsvSource  # noqa: E402
from quantcore.data.mock_source import MockSource  # noqa: E402
from quantcore.engine import state_store  # noqa: E402
from quantcore.engine.live import LiveEngine  # noqa: E402
from quantcore.engine.metrics import compute_metrics  # noqa: E402
from quantcore.exchange_client import ExchangeClient  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402
from quantcore.strategies.rule_engine import RuleError, validate_definition  # noqa: E402
from quantcore.utils import safe_float, safe_int  # noqa: E402

TEST_CFG = {
    "capital": 100000.0,
    "data": {"source": "mock", "timeframe": "1h",
             "mock_bar_seconds": 6, "mock_history_bars": 200},
    "broker": {"type": "paper"},
    "risk": {"qty_step": 0.0001, "min_notional": 10},
    "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004,
             "slippage_bps": 4, "spread_bps": 2},
    "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
}


class UtilsTest(unittest.TestCase):
    def test_safe_numbers_handle_inf_and_nan(self) -> None:
        self.assertEqual(safe_float("inf"), 0.0)
        self.assertEqual(safe_float("nan", 1.5), 1.5)
        self.assertEqual(safe_int("inf", 7), 7)
        self.assertEqual(safe_int("nan", 7), 7)
        self.assertEqual(safe_int("1e400", 7), 7)
        self.assertEqual(safe_int("12.9"), 12)


class ConfigSavePathTest(unittest.TestCase):
    def tearDown(self) -> None:
        cfg_mod._ACTIVE_PATH = None

    def test_save_writes_back_to_custom_config_file(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="qc-cfg-")
        target = os.path.join(tmpdir, "my.json")
        with open(target, "w", encoding="utf-8") as fh:
            json.dump({"capital": 123.0}, fh)
        cfg = cfg_mod.load(target)
        self.assertAlmostEqual(cfg["capital"], 123.0)
        cfg["capital"] = 456.0
        cfg_mod.save(cfg)                  # 应写回 my.json，而不是默认 config.json
        with open(target, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertAlmostEqual(saved["capital"], 456.0)
        os.unlink(target)
        os.rmdir(tmpdir)


class PortfolioTest(unittest.TestCase):
    def test_apply_account_keeps_short_peak_only_same_direction(self) -> None:
        pf = Portfolio(100000.0)
        pf.open_short("BTC/USDT", 1.0, 100.0, 0.0)
        pf.update_prices({"BTC/USDT": 80.0})      # 空头谷值 = 80
        self.assertAlmostEqual(pf.position("BTC/USDT").peak, 80.0)
        ok = pf.apply_account({
            "cash": 100000.0,
            "positions": [{"symbol": "BTC/USDT", "qty": -1.0, "avg_cost": 100.0,
                           "last": 90.0}],
        })
        self.assertTrue(ok)
        self.assertAlmostEqual(pf.position("BTC/USDT").peak, 80.0)

    def test_apply_account_resets_peak_when_direction_flips(self) -> None:
        pf = Portfolio(100000.0)
        pf.buy("BTC/USDT", 1.0, 100.0, 0.0)
        pf.update_prices({"BTC/USDT": 150.0})
        ok = pf.apply_account({
            "cash": 100000.0,
            "positions": [{"symbol": "BTC/USDT", "qty": -1.0, "avg_cost": 120.0,
                           "last": 120.0}],
        })
        self.assertTrue(ok)
        self.assertAlmostEqual(pf.position("BTC/USDT").peak, 120.0)


class MetricsTest(unittest.TestCase):
    def test_cover_trades_count_as_closed(self) -> None:
        curve = [{"ts": 1, "total": 10000.0, "market_value": 0.0},
                 {"ts": 2, "total": 10100.0, "market_value": 0.0}]
        trades = [
            {"side": "short", "qty": 1, "price": 100, "fee": 1, "pnl": 0.0},
            {"side": "cover", "qty": 1, "price": 90, "fee": 1, "pnl": 50.0},
            {"side": "buy", "qty": 1, "price": 100, "fee": 1, "pnl": 0.0},
            {"side": "sell", "qty": 1, "price": 90, "fee": 1, "pnl": -20.0},
        ]
        m = compute_metrics(curve, trades, 10000.0)
        self.assertEqual(m["closed_count"], 2)
        self.assertEqual(m["win_rate"], 50.0)
        self.assertAlmostEqual(m["avg_win"], 50.0)
        self.assertAlmostEqual(m["avg_loss"], 20.0)


class RuleEngineTest(unittest.TestCase):
    def _raw(self, **overrides) -> dict:
        raw = {
            "name": "测试策略",
            "entry": {"logic": "and", "rules": [
                {"left": {"kind": "indicator", "name": "rsi", "params": {"period": 14}},
                 "op": "<", "right": {"kind": "value", "value": 30}},
            ]},
            "exit": {"logic": "or", "rules": [
                {"left": {"kind": "indicator", "name": "rsi", "params": {"period": 14}},
                 "op": ">", "right": {"kind": "value", "value": 70}},
            ]},
        }
        raw.update(overrides)
        return raw

    def test_bad_params_type_raises_rule_error(self) -> None:
        raw = self._raw()
        raw["entry"]["rules"][0]["left"]["params"] = "坏参数"
        with self.assertRaises(RuleError):
            validate_definition(raw)

    def test_non_finite_value_raises_rule_error(self) -> None:
        raw = self._raw()
        raw["entry"]["rules"][0]["right"]["value"] = "nan"
        with self.assertRaises(RuleError):
            validate_definition(raw)


class _DummyHandler:
    def __init__(self, length: int):
        self.headers = {"Content-Length": str(length)}
        self.rfile = None


class ServerGuardTest(unittest.TestCase):
    def test_oversized_body_rejected_with_413(self) -> None:
        from quantcore.api.app import AppError
        with self.assertRaises(AppError) as ctx:
            ApiHandler._read_body(_DummyHandler(MAX_BODY_BYTES + 1))
        self.assertEqual(ctx.exception.status, 413)

    def test_app_helpers_normalize_inputs(self) -> None:
        app = App(TEST_CFG)
        lev_conf = cfg_mod.leverage_conf(TEST_CFG)
        self.assertEqual(app._resolve_leverage({"leverage": "3"}, lev_conf), 3.0)
        self.assertEqual(app._symbol_list({"symbols": "BTC/USDT"}), ["BTC/USDT"])
        with self.assertRaises(Exception):
            app._resolve_leverage({"leverage": "nan"}, lev_conf)


class ConfirmOrderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.mkdtemp(prefix="qc-confirm-")
        self._orig_state_path = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(self._tmpdir, "state.json")
        self.source = MockSource(bar_seconds=6, history_bars=200,
                                 timeframe_seconds=3600)
        self.broker = PaperBroker(lambda sym: self.source.get_quote(sym),
                                  {"taker_rate": 0.0008, "maker_rate": 0.0004,
                                   "spread_bps": 2, "depth_levels": 6})
        self.engine = LiveEngine(TEST_CFG, self.source, self.broker,
                                 get_strategy("ma_cross", {}), ["BTC/USDT"],
                                 mode="semi", capital=100000.0)

    def tearDown(self) -> None:
        cfg_mod.STATE_PATH = self._orig_state_path
        for name in os.listdir(self._tmpdir):
            try:
                os.unlink(os.path.join(self._tmpdir, name))
            except OSError:
                pass
        os.rmdir(self._tmpdir)

    def test_failed_confirm_keeps_pending_order(self) -> None:
        order = self.engine._make_order("BTC/USDT", "buy", 0.01, 50000.0,
                                        "测试", "signal", "long")
        self.engine.pending.append(order)
        self.engine.quotes.pop("BTC/USDT", None)   # 没有行情 → 校验失败
        res = self.engine.confirm(order.id)
        self.assertFalse(res["ok"])
        self.assertIn(order, self.engine.pending)


class CsvSourceTest(unittest.TestCase):
    def test_bad_file_skipped_and_ohlc_normalized(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="qc-csv-")
        good = os.path.join(tmpdir, "BTC-USDT.csv")
        with open(good, "w", encoding="utf-8") as fh:
            fh.write("date,open,high,low,close,volume\n")
            fh.write("2026-01-02 00:00:00,100,90,80,95,10\n")
            fh.write("2026-01-02 01:00:00,95,99,94,96,12\n")
        bad = os.path.join(tmpdir, "ETH-USDT.csv")
        with open(bad, "wb") as fh:
            fh.write(b"\xff\xfe\x00\x00not-a-csv")
        src = CsvSource({"dir": tmpdir})
        self.assertIn("BTC/USDT", src._cache)
        self.assertNotIn("ETH/USDT", src._cache)
        bar = src.get_bars("BTC/USDT", 10)[0]
        self.assertGreaterEqual(bar.high, max(bar.open, bar.close))
        self.assertLessEqual(bar.low, min(bar.open, bar.close))
        for name in os.listdir(tmpdir):
            os.unlink(os.path.join(tmpdir, name))
        os.rmdir(tmpdir)


class ExchangeClientTest(unittest.TestCase):
    def test_bad_timeout_config_falls_back(self) -> None:
        client = ExchangeClient({"timeout": "坏数据", "retries": "坏数据"})
        self.assertEqual(client.timeout, 8.0)
        self.assertEqual(client.retries, 2)


if __name__ == "__main__":
    unittest.main()
