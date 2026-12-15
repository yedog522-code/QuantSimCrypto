"""时间加速 / 步进 / 快进下的行情波动测试。

回归的问题：
    1. 高倍加速（1800×/7200×）时每根 1 小时 K 线只采到一个价格，
       open=high=low=close，画出来是一排零振幅平线 → 「加速了但波动不明显」
    2. 手动步进 / 跳转 / 快进只改时钟、完全不推价格，K 线被补成平线
    3. 暂停恢复时 offset 把暂停时长算了两遍，虚拟时间会突然往前跳
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


class TimeVolatilityTest(unittest.TestCase):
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
        from backend.services import admin_service, debug_service

        cls.debug = debug_service
        cls.admin = admin_service
        db.init_db()
        cls.clock = ExchangeClock()
        RT.clock = cls.clock
        cls.market = MarketEngine(cls.clock)
        RT.market = cls.market
        cls.actor = {"id": 1, "username": "tester", "role": "admin"}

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
        # 不把时钟往回拨：虚拟时间保持单调向前，避免把上一用例生成的未来 K 线当基准
        self.clock.set_speed(0)
        self.market.set_paused(False)
        self.market.reset_clock_baseline()

    # ------------------------------------------------------------ 工具
    def _recent_bars(self, symbol: str, count: int) -> list[dict]:
        bars = self.market.klines(symbol, 500)
        return bars[-count:]

    def _bar_range_pct(self, bar: dict) -> float:
        return (bar["high"] - bar["low"]) / bar["close"] * 100

    # ------------------------------------------------------------ 高倍加速
    def test_01_high_speed_klines_have_real_range(self) -> None:
        for speed in (60, 240):        # 1800× 与 7200×
            self.clock.set_speed(speed)
            p0 = self.market.last_price("BTC/USDT")
            for _ in range(8):
                self.assertTrue(self.market.tick(force=True))
            p1 = self.market.last_price("BTC/USDT")
            self.assertNotAlmostEqual(p0, p1, places=4,
                                      msg=f"{speed} 分钟/tick 下价格没有波动")
            bars = self._recent_bars("BTC/USDT", 8)
            self.assertEqual(len(bars), 8)
            flats = [b for b in bars if b["high"] <= b["low"]]
            self.assertEqual(flats, [], f"{speed} 分钟/tick 下出现零振幅 K 线")
            avg_range = sum(self._bar_range_pct(b) for b in bars) / len(bars)
            self.assertGreater(avg_range, 0.3,
                               f"{speed} 分钟/tick 下 K 线平均振幅过小: {avg_range:.3f}%")

    def test_02_accelerated_bars_survive_persistence(self) -> None:
        """落盘后的 K 线同样有振幅（不是只在内存里好看）。"""
        self.clock.set_speed(60)
        for _ in range(3):
            self.market.tick(force=True)
        last = self.market.klines("BTC/USDT", 1)[0]
        row = db.query_one(
            "SELECT * FROM klines WHERE symbol = ? AND ts = ?",
            ("BTC/USDT", last["ts"]))
        self.assertIsNotNone(row)
        self.assertGreater(row["high"], row["low"])
        self.assertGreater(row["volume"], 0.0)

    # ------------------------------------------------------------ 手动步进 / 跳转 / 快进
    def test_03_step_simulates_price_and_klines(self) -> None:
        self.clock.set_speed(0)
        p0 = self.market.last_price("BTC/USDT")
        before_ts = self.market.klines("BTC/USDT", 1)[0]["ts"]
        self.debug.step(self.actor, 60)
        p1 = self.market.last_price("BTC/USDT")
        self.assertNotAlmostEqual(p0, p1, places=4, msg="时间步进后价格应同步波动")
        bars = self._recent_bars("BTC/USDT", 3)
        self.assertTrue(any(b["ts"] > before_ts for b in bars))
        new_bars = [b for b in bars if b["ts"] > before_ts]
        self.assertTrue(new_bars)
        for bar in new_bars:
            self.assertGreater(bar["high"], bar["low"], "步进补出的 K 线不能是平线")

    def test_04_jump_simulates_intermediate_hours(self) -> None:
        self.clock.set_speed(0)
        p0 = self.market.last_price("BTC/USDT")
        before_ts = self.market.klines("BTC/USDT", 1)[0]["ts"]
        stamp = time.strftime("%Y-%m-%d %H:%M",
                              time.gmtime(self.clock.now() + 3 * 3600))
        self.debug.jump_to(self.actor, stamp)
        p1 = self.market.last_price("BTC/USDT")
        self.assertNotAlmostEqual(p0, p1, places=4, msg="时间跳转后价格应同步波动")
        bars = self.market.klines("BTC/USDT", 500)
        new_bars = [b for b in bars if b["ts"] > before_ts][-4:]
        self.assertGreaterEqual(len(new_bars), 2)
        for bar in new_bars:
            self.assertGreater(bar["high"], bar["low"],
                               f"跳转补出的 K 线 {bar['ts']} 是平线")

    def test_05_legacy_step_and_fast_forward_move_price(self) -> None:
        """QuantCore 时间面板走旧接口 /api/market/clock：步进/快进必须带动行情。"""
        self.clock.set_speed(0)
        p0 = self.market.last_price("BTC/USDT")
        self.admin.time_control(self.clock, {"action": "step", "minutes": 60})
        p1 = self.market.last_price("BTC/USDT")
        self.assertNotAlmostEqual(p0, p1, places=4, msg="旧接口步进后价格应波动")

        p2 = self.market.last_price("BTC/USDT")
        self.admin.time_control(self.clock, {"action": "fast_forward", "count": 2})
        p3 = self.market.last_price("BTC/USDT")
        self.assertNotAlmostEqual(p2, p3, places=4, msg="旧接口快进后价格应波动")

    def test_06_legacy_fast_forward_rejects_bad_count(self) -> None:
        with self.assertRaises(Exception):
            self.admin.time_control(self.clock, {"action": "fast_forward", "count": 0})
        with self.assertRaises(Exception):
            self.admin.time_control(self.clock,
                                    {"action": "fast_forward", "count": 999999})

    # ------------------------------------------------------------ 暂停恢复
    def test_07_pause_resume_does_not_double_jump(self) -> None:
        self.clock.reset()
        self.clock.set_speed(0)
        self.clock.step(3600)                 # 先制造 1 小时 offset
        self.debug.set_paused(self.actor, 1)
        frozen = self.clock.now()
        time.sleep(0.15)
        self.assertEqual(self.clock.now(), frozen)
        self.debug.set_paused(self.actor, 0)
        resumed = self.clock.now()
        # 旧实现会把暂停时长算两遍（这里会跳 ~0.3 秒）；修复后应无缝衔接
        self.assertLess(abs(resumed - frozen), 0.08)

    def test_08_paused_market_does_not_move_on_step(self) -> None:
        """行情暂停时手动步进只走时间，价格保持冻结。"""
        self.clock.reset()
        self.clock.set_speed(0)
        self.market.reset_clock_baseline()
        self.debug.set_paused(self.actor, 1)
        p0 = self.market.last_price("BTC/USDT")
        self.debug.step(self.actor, 60)
        p1 = self.market.last_price("BTC/USDT")
        self.assertAlmostEqual(p0, p1, places=8)
        self.debug.set_paused(self.actor, 0)


if __name__ == "__main__":
    unittest.main()
