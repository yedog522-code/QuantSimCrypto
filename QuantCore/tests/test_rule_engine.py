"""规则化自定义策略测试。

这条链路是「策略编写」功能的核心：前端把条件拼成 JSON，
后端校验、存盘、再解释执行。任何一环松了，用户就会看到
「保存成功但回测没信号」这种最难查的问题。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore import strategies as stg  # noqa: E402
from quantcore.core.models import Bar  # noqa: E402
from quantcore.strategies.rule_engine import (RuleError, RuleStrategy,  # noqa: E402
                                              make_key, validate_definition)


def bars_from_closes(closes: list[float]) -> list[Bar]:
    out = []
    for i, close in enumerate(closes):
        out.append(Bar(ts=1_700_000_000 + i * 3600, open=close - 0.5,
                       high=close + 1.0, low=close - 1.0, close=close,
                       volume=100.0))
    return out


def definition(name: str = "测试策略") -> dict:
    return {
        "name": name,
        "entry": {"logic": "and", "rules": [
            {"left": {"kind": "indicator", "name": "price", "params": {}},
             "op": ">", "right": {"kind": "value", "value": 0}},
        ]},
        "exit": {"logic": "or", "rules": [
            {"left": {"kind": "indicator", "name": "price", "params": {}},
             "op": "<", "right": {"kind": "value", "value": 0}},
        ]},
    }


class ValidateTest(unittest.TestCase):
    def test_ok(self) -> None:
        clean = validate_definition(definition())
        self.assertEqual(clean["name"], "测试策略")
        self.assertEqual(len(clean["entry"]["rules"]), 1)

    def test_empty_name(self) -> None:
        with self.assertRaises(RuleError):
            validate_definition(definition(""))

    def test_no_rules(self) -> None:
        raw = definition()
        raw["entry"]["rules"] = []
        with self.assertRaises(RuleError):
            validate_definition(raw)

    def test_bad_operator(self) -> None:
        raw = definition()
        raw["entry"]["rules"][0]["op"] = "≈"
        with self.assertRaises(RuleError):
            validate_definition(raw)

    def test_unknown_indicator(self) -> None:
        raw = definition()
        raw["entry"]["rules"][0]["left"] = {"kind": "indicator", "name": "magic"}
        with self.assertRaises(RuleError):
            validate_definition(raw)

    def test_params_clamped(self) -> None:
        raw = definition()
        raw["entry"]["rules"][0]["right"] = {
            "kind": "indicator", "name": "rsi", "params": {"period": 9999}}
        clean = validate_definition(raw)
        self.assertLessEqual(clean["entry"]["rules"][0]["right"]["params"]["period"], 60)

    def test_key_unique(self) -> None:
        k1 = make_key("同名策略")
        k2 = make_key("同名策略", {k1})
        self.assertNotEqual(k1, k2)


class RuleStrategyTest(unittest.TestCase):
    def test_always_true_entry(self) -> None:
        definition_ = {"key": "custom_t", **validate_definition(definition())}
        strategy = RuleStrategy(definition_)
        bars = bars_from_closes([100 + i for i in range(40)])
        signal = strategy.evaluate("BTC/USDT", bars, None)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.action, "buy")

    def test_exit_never_fires_on_positive_prices(self) -> None:
        definition_ = {"key": "custom_t", **validate_definition(definition())}
        strategy = RuleStrategy(definition_)
        bars = bars_from_closes([100 + i for i in range(40)])
        pos = {"qty": 1.0, "avg_cost": 100.0, "pnl_pct": 1.0}
        self.assertIsNone(strategy.evaluate("BTC/USDT", bars, pos))

    def test_cross_up(self) -> None:
        raw = {
            "name": "金叉测试",
            "entry": {"logic": "and", "rules": [
                {"left": {"kind": "indicator", "name": "ma", "params": {"period": 3}},
                 "op": "cross_up",
                 "right": {"kind": "indicator", "name": "ma", "params": {"period": 8}}},
            ]},
            "exit": {"logic": "or", "rules": [
                {"left": {"kind": "indicator", "name": "price", "params": {}},
                 "op": "<", "right": {"kind": "value", "value": 0}},
            ]},
        }
        definition_ = {"key": "custom_cross", **validate_definition(raw)}
        strategy = RuleStrategy(definition_)
        # 先跌后涨：短均线会在某一根上穿长均线
        closes = [100 - i * 0.5 for i in range(20)] + [90 + i * 1.5 for i in range(25)]
        bars = bars_from_closes(closes)
        hit = False
        for i in range(strategy.warmup, len(bars)):
            if strategy.evaluate("BTC/USDT", bars, None, index=i):
                hit = True
                break
        self.assertTrue(hit, "先跌后涨的序列里应该出现均线上穿")

    def test_warmup_covers_params(self) -> None:
        raw = definition()
        raw["entry"]["rules"][0]["right"] = {
            "kind": "indicator", "name": "ma", "params": {"period": 200}}
        definition_ = {"key": "custom_w", **validate_definition(raw)}
        self.assertGreaterEqual(RuleStrategy(definition_).warmup, 200)


class StorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self.tmp.close()
        # 先写一个空文件：否则 _seed_if_missing 会把示例策略复制进来，
        # 测试就不是在「干净仓库」上跑了。
        with open(self.tmp.name, "w", encoding="utf-8") as fh:
            fh.write('{"items": []}')
        self._old_path = cfg_mod.CUSTOM_STRATEGY_PATH
        cfg_mod.CUSTOM_STRATEGY_PATH = self.tmp.name
        stg._CUSTOM_CACHE = None

    def tearDown(self) -> None:
        cfg_mod.CUSTOM_STRATEGY_PATH = self._old_path
        stg._CUSTOM_CACHE = None
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_create_read_delete(self) -> None:
        created = stg.create_custom(definition("我的策略"))
        key = created["key"]
        self.assertTrue(key.startswith("custom_"))
        self.assertTrue(stg.has_strategy(key))
        self.assertEqual(len(stg.load_custom(force=True)), 1)

        strategy = stg.get_strategy(key)
        self.assertIsInstance(strategy, RuleStrategy)
        self.assertEqual(strategy.name, "我的策略")

        stg.delete_custom(key)
        self.assertFalse(stg.has_strategy(key))

    def test_update(self) -> None:
        created = stg.create_custom(definition("旧名字"))
        stg.update_custom(created["key"], definition("新名字"))
        self.assertEqual(stg.get_custom(created["key"])["name"], "新名字")

    def test_delete_missing_raises(self) -> None:
        with self.assertRaises(RuleError):
            stg.delete_custom("custom_not_exist")


if __name__ == "__main__":
    unittest.main()
