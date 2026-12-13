"""回测引擎测试。

最关心两件事：
    1. 有没有未来函数（信号必须「下一根开盘」成交，不能当天收盘就成交）
    2. 指标和净值曲线是否自洽（期末资产 = 曲线最后一点）
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore.core.models import Bar  # noqa: E402
from quantcore.engine.backtest import BacktestEngine  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402
from quantcore.strategies.rule_engine import RuleStrategy, validate_definition  # noqa: E402

FEES = {"taker_rate": 0.0008, "maker_rate": 0.0004, "slippage_bps": 4}
RISK = {"qty_step": 0.0001, "min_notional": 10, "max_positions": 3,
        "max_position_pct": 0.5, "max_order_pct": 0.5, "stop_loss_pct": 0.5,
        "take_profit_pct": 0.9, "trailing_stop_pct": 0.0, "max_daily_loss_pct": 0.9}


def make_bars(closes: list[float], opens: list[float] | None = None) -> list[Bar]:
    out = []
    for i, close in enumerate(closes):
        open_p = opens[i] if opens else close - 0.5
        out.append(Bar(ts=1_700_000_000 + i * 3600, open=open_p,
                       high=max(open_p, close) + 1, low=min(open_p, close) - 1,
                       close=close, volume=1000.0))
    return out


def always_buy() -> RuleStrategy:
    raw = {
        "name": "永远买",
        "entry": {"logic": "and", "rules": [
            {"left": {"kind": "indicator", "name": "price", "params": {}},
             "op": ">", "right": {"kind": "value", "value": 0}},
        ]},
        "exit": {"logic": "or", "rules": [
            {"left": {"kind": "indicator", "name": "price", "params": {}},
             "op": "<", "right": {"kind": "value", "value": 0}},
        ]},
    }
    return RuleStrategy({"key": "custom_buy", **validate_definition(raw)})


class BacktestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = BacktestEngine(RISK, FEES, periods_per_year=8760)

    def test_no_lookahead(self) -> None:
        """信号在收盘产生，成交价必须是下一根的开盘价（加滑点）。"""
        closes = [100 + i for i in range(60)]
        opens = [c - 0.5 for c in closes]
        bars = make_bars(closes, opens)
        strategy = always_buy()
        result = self.engine.run(strategy, {"BTC/USDT": bars}, 100000.0,
                                 {"BTC/USDT": "比特币"})
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(len(result["trades"]), 1)

        first = result["trades"][0]
        idx = strategy.warmup + 1          # 第 warmup 根出信号，下一根成交
        expected = round(opens[idx] * (1 + 4 / 10000), 6)
        self.assertAlmostEqual(first["price"], expected, places=4)

    def test_metrics_consistency(self) -> None:
        closes = [100 + i * 0.8 for i in range(200)]
        bars = make_bars(closes)
        result = self.engine.run(always_buy(), {"BTC/USDT": bars}, 50000.0)
        metrics = result["metrics"]
        curve = result["equity_curve"]

        self.assertEqual(metrics["initial"], 50000.0)
        self.assertAlmostEqual(metrics["final"], curve[-1]["total"], places=2)
        self.assertAlmostEqual(metrics["total_return"],
                               (curve[-1]["total"] / 50000.0 - 1) * 100, places=1)
        self.assertGreaterEqual(metrics["max_drawdown"], 0)
        self.assertEqual(metrics["trade_count"], len(result["trades"]))
        self.assertEqual(len(metrics["drawdown_series"]), len(curve))
        self.assertGreater(metrics["total_return"], 0)

    def test_benchmark_present(self) -> None:
        bars = make_bars([100 + i for i in range(120)])
        result = self.engine.run(get_strategy("ma_cross"), {"BTC/USDT": bars}, 10000.0)
        self.assertEqual(len(result["benchmark_curve"]), result["bars_used"])
        self.assertIn("benchmark_return", result["metrics"])

    def test_empty_data(self) -> None:
        result = self.engine.run(get_strategy("ma_cross"), {}, 10000.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["equity_curve"], [])

    def test_short_history(self) -> None:
        bars = make_bars([100 + i for i in range(10)])
        result = self.engine.run(get_strategy("ma_cross"), {"BTC/USDT": bars}, 10000.0)
        self.assertFalse(result["ok"])
        self.assertIn("太少", result["message"])

    def test_stop_loss_triggered(self) -> None:
        """买完立刻暴跌，止损必须在同一根 K 线里被触发。"""
        closes = [100.0] * 30 + [100.0, 60.0, 59.0, 58.0]
        bars = make_bars(closes)
        risk = dict(RISK, stop_loss_pct=0.1)
        engine = BacktestEngine(risk, FEES, periods_per_year=8760)
        result = engine.run(always_buy(), {"BTC/USDT": bars}, 10000.0)
        sells = [t for t in result["trades"] if t["side"] == "sell"]
        self.assertTrue(sells)
        self.assertIn("止损", sells[0]["reason"])


if __name__ == "__main__":
    unittest.main()
