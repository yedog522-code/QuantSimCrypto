"""挂单被新委托取代的回归测试。

背景：交易所（SimMarket）会给平仓挂单冻结持仓 / 资金。如果引擎不先撤掉
同币种、同买卖侧、同方向的旧挂单，新单（尤其是止损平仓单）就会被交易所
以「可平数量不足」拒绝，止损因此失效。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quantcore import config as cfg_mod  # noqa: E402
from quantcore.data.mock_source import MockSource  # noqa: E402
from quantcore.engine.live import LiveEngine  # noqa: E402
from quantcore.strategies import get_strategy  # noqa: E402

TEST_CFG = {
    "capital": 100000.0,
    "data": {"source": "mock", "timeframe": "1h",
             "mock_bar_seconds": 6, "mock_history_bars": 200},
    "broker": {"type": "simmarket"},
    "risk": {"qty_step": 0.0001, "min_notional": 10},
    "fees": {"taker_rate": 0.0008, "maker_rate": 0.0004,
             "slippage_bps": 4, "spread_bps": 2},
    "engine": {"tick_interval": 1.0, "warmup_bars": 60, "clock_sync": False},
}


class PendingBroker:
    """所有限价单都挂着不成交的通道替身。"""

    name = "simmarket"
    label = "测试通道"
    external = False

    def __init__(self):
        self.seq = 0
        self.cancelled: list[str] = []
        self.placed: list[dict] = []

    def place_order(self, symbol, side, qty, price=None, order_type="limit",
                    direction="long") -> dict:
        self.seq += 1
        self.placed.append({"id": str(self.seq), "symbol": symbol, "side": side,
                            "direction": direction, "qty": qty, "price": price})
        return {"ok": True, "broker_order_id": str(self.seq), "status": "submitted",
                "filled_qty": 0.0, "filled_amount": 0.0, "price": 0.0, "fee": 0.0,
                "reason": ""}

    def cancel_order(self, order_id) -> dict:
        self.cancelled.append(str(order_id))
        return {"ok": True, "cancelled_qty": 0.0}

    def list_orders(self, limit: int = 50) -> list[dict]:
        return []


class CloseOrderReplaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="qc-replace-")
        cls._orig_state_path = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = os.path.join(cls.tmpdir, "state.json")
        cls.source = MockSource(bar_seconds=6, history_bars=200,
                                timeframe_seconds=3600)
        cls.source.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        cfg_mod.STATE_PATH = cls._orig_state_path
        for name in os.listdir(cls.tmpdir):
            try:
                os.unlink(os.path.join(cls.tmpdir, name))
            except OSError:
                pass
        os.rmdir(cls.tmpdir)

    def setUp(self) -> None:
        if os.path.exists(cfg_mod.STATE_PATH):
            os.unlink(cfg_mod.STATE_PATH)

    def make_engine(self, broker) -> LiveEngine:
        return LiveEngine(TEST_CFG, self.source, broker,
                          get_strategy("ma_cross", {}), ["BTC/USDT"],
                          mode="auto", capital=100000.0)

    def test_01_new_close_order_cancels_stale_same_side_order(self) -> None:
        broker = PendingBroker()
        engine = self.make_engine(broker)
        engine._dispatch("BTC/USDT", "buy", 0.5, 100.0, "平空信号", "signal",
                         direction="short")
        self.assertEqual(len(engine.open_orders), 1)
        first = engine.open_orders[0]
        self.assertEqual(broker.cancelled, [])

        # 旧平空单还没成交，止损又发来一张新的平空单：先撤旧单，再下新单
        engine._dispatch("BTC/USDT", "buy", 0.5, 101.0, "止损", "risk",
                         direction="short")
        self.assertEqual(broker.cancelled, [first.broker_order_id])
        self.assertEqual(first.status, "cancelled")
        self.assertIn("被新委托取代", first.reason)
        self.assertEqual(len(engine.open_orders), 1)
        self.assertNotEqual(engine.open_orders[0].broker_order_id,
                            first.broker_order_id)
        self.assertEqual(len(broker.placed), 2)

    def test_02_different_direction_or_side_kept(self) -> None:
        broker = PendingBroker()
        engine = self.make_engine(broker)
        engine._dispatch("BTC/USDT", "buy", 0.5, 100.0, "开多", "signal",
                         direction="long")
        # 不同方向 / 不同买卖侧的单不该被误撤
        engine._dispatch("BTC/USDT", "buy", 0.5, 100.0, "平空", "signal",
                         direction="short")
        engine._dispatch("BTC/USDT", "sell", 0.5, 100.0, "平多", "signal",
                         direction="long")
        self.assertEqual(broker.cancelled, [])
        self.assertEqual(len(engine.open_orders), 3)

    def test_03_cancel_failure_does_not_block_new_order(self) -> None:
        class FlakyBroker(PendingBroker):
            def cancel_order(self, order_id) -> dict:
                from quantcore.brokers.base import BrokerError
                raise BrokerError("not_cancellable", "该委托已结束，无法撤销")

        broker = FlakyBroker()
        engine = self.make_engine(broker)
        engine._dispatch("BTC/USDT", "buy", 0.5, 100.0, "平空", "signal",
                         direction="short")
        engine._dispatch("BTC/USDT", "buy", 0.5, 101.0, "止损", "risk",
                         direction="short")
        # 撤单失败不抛错、不阻塞新单；旧单留给挂单对账去更新
        self.assertEqual(len(broker.placed), 2)
        self.assertEqual(len(engine.open_orders), 2)


if __name__ == "__main__":
    unittest.main()
