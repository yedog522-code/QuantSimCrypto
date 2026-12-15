"""调试台测试：时间控制、暂停、行情快进、结算。

这些东西出错的后果不是「界面难看」，而是账本时间错乱、资产曲线断档，
所以每一个旋钮都要有测试盯着。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db  # noqa: E402


def setup_module_db() -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    config.DB_PATH = tmp.name
    config.SEED_KLINES = 120
    db._CONN = None
    return tmp.name


class DebugConsoleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db_path = setup_module_db()
        from backend.clock import ExchangeClock
        from backend.market import MarketEngine
        from backend.runtime import RT
        from backend.services import (account_service, admin_service,
                                      debug_service, trading_service)

        cls.debug = debug_service
        cls.trading = trading_service
        cls.account_service = account_service
        cls.admin = admin_service
        db.init_db()
        cls.clock = ExchangeClock()
        RT.clock = cls.clock
        cls.market = MarketEngine(cls.clock)
        RT.market = cls.market
        cls.user = account_service.register("dbg", "dbg123456", "调试员")
        cls.uid = cls.user["user"]["id"]
        cls.actor = {"id": cls.uid, "username": "dbg", "role": "trader"}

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
        # 每个用例都从「实时、运行中、24 小时周期」开始，互不污染
        self.clock.reset()
        self.market.set_paused(False)
        db.set_setting("settle_mode", "auto")
        db.set_setting("settle_period_hours", "24")

    # ------------------------------------------------------------ 时间控制
    def test_01_status_shape(self) -> None:
        st = self.debug.status()
        for key in ("clock", "engine", "settle", "presets", "limits",
                    "counters", "recent_audit"):
            self.assertIn(key, st)
        for key in ("virtual_time", "offset_text", "speed_label", "paused",
                    "presets", "limits"):
            self.assertIn(key, st["clock"])
        self.assertTrue(st["presets"])
        self.assertEqual(st["settle"]["period_hours"], 24)

    def test_02_set_speed_and_reset(self) -> None:
        st = self.debug.set_speed(self.actor, 60)
        self.assertEqual(st["clock"]["step_minutes"], 60)
        self.assertTrue(st["clock"]["accelerated"])
        self.assertAlmostEqual(st["clock"]["speed_ratio"], 1800.0, places=0)

        st = self.debug.set_speed(self.actor, 0)
        self.assertFalse(st["clock"]["accelerated"])

    def test_03_speed_out_of_range(self) -> None:
        with self.assertRaises(Exception):
            self.debug.set_speed(self.actor, -1)
        with self.assertRaises(Exception):
            self.debug.set_speed(self.actor, config.MAX_STEP_MINUTES + 1)

    def test_04_step_moves_virtual_time(self) -> None:
        before = self.clock.now()
        res = self.debug.step(self.actor, 60)
        self.assertIn("status", res)
        self.assertGreaterEqual(self.clock.now() - before, 3599)
        self.assertGreaterEqual(self.clock.status()["offset_seconds"], 3599)

    def test_05_step_out_of_range(self) -> None:
        with self.assertRaises(Exception):
            self.debug.step(self.actor, 0)
        with self.assertRaises(Exception):
            self.debug.step(self.actor, config.MAX_ADVANCE_MINUTES + 1)

    def test_06_jump_forward_only(self) -> None:
        future = self.clock.now() + 3 * 3600
        stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(future))
        res = self.debug.jump_to(self.actor, stamp)
        self.assertIn("status", res)
        self.assertGreaterEqual(self.clock.now(), future - 120)

        past = time.strftime("%Y-%m-%d %H:%M",
                             time.gmtime(self.clock.now() - 3600))
        with self.assertRaises(Exception):
            self.debug.jump_to(self.actor, past)

    def test_07_pause_freezes_clock_and_market(self) -> None:
        self.debug.set_paused(self.actor, 1)
        self.assertTrue(self.market.paused)
        frozen = self.clock.now()
        time.sleep(0.05)
        self.assertEqual(self.clock.now(), frozen)

        ticks = self.market.ticks
        self.assertFalse(self.market.tick())      # 暂停时自动 tick 不动
        self.assertEqual(self.market.ticks, ticks)

        # 单步是人为操作，暂停时也要能走一格
        self.assertEqual(self.market.fast_forward(1), 1)
        self.assertEqual(self.market.ticks, ticks + 1)
        self.assertEqual(self.clock.now(), frozen)  # 虚拟时间仍然冻结

        self.debug.set_paused(self.actor, 0)
        self.assertFalse(self.market.paused)
        self.assertGreaterEqual(self.clock.now(), frozen)

    # ------------------------------------------------------------ 行情快进
    def test_08_fast_forward_ticks(self) -> None:
        before = self.market.ticks
        res = self.debug.fast_forward(self.actor, 5)
        self.assertEqual(res["advanced"], 5)
        self.assertEqual(res["ticks"], before + 5)

    def test_09_fast_forward_limit(self) -> None:
        with self.assertRaises(Exception):
            self.debug.fast_forward(self.actor, 0)
        with self.assertRaises(Exception):
            self.debug.fast_forward(self.actor, self.debug.MAX_TICKS_PER_CALL + 1)

    # ------------------------------------------------------------ 结算
    def test_10_period_key_granularity(self) -> None:
        ts = self.clock.now()
        db.set_setting("settle_period_hours", "24")
        self.assertTrue(self.trading.period_key(ts).endswith("00:00"))
        db.set_setting("settle_period_hours", "4")
        key = self.trading.period_key(ts)
        hour = int(key.split(" ")[1].split(":")[0])
        self.assertEqual(hour % 4, 0)
        db.set_setting("settle_period_hours", "24")

    def test_11_settle_writes_snapshot_once(self) -> None:
        first = self.trading.settle(force=True)
        self.assertTrue(first["settled"])
        self.assertGreaterEqual(first["accounts"], 1)

        rows = self.debug.snapshots(10)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["period"], first["period"])

        again = self.trading.settle()
        self.assertFalse(again["settled"])     # 同周期不重复写

    def test_12_settle_mode_manual_blocks_auto(self) -> None:
        self.debug.set_settle_config(self.actor, mode="manual")
        self.assertEqual(self.trading.settle_mode(), "manual")
        result = self.trading.auto_settle()
        self.assertFalse(result["settled"])

        self.debug.set_settle_config(self.actor, mode="auto")
        self.assertEqual(self.trading.settle_mode(), "auto")

    def test_13_settle_config_validation(self) -> None:
        with self.assertRaises(Exception):
            self.debug.set_settle_config(self.actor, mode="sometimes")
        with self.assertRaises(Exception):
            self.debug.set_settle_config(self.actor, hours=7)

    def test_14_settle_multi_periods(self) -> None:
        res = self.debug.settle_now(self.actor, 3, advance=1)
        periods = res["periods"]
        self.assertEqual(len(periods), 3)
        self.assertEqual(len(set(periods)), 3)      # 三个不同的周期
        self.assertGreaterEqual(res["status"]["counters"]["snapshots"], 3)

    def test_15_settle_times_limit(self) -> None:
        with self.assertRaises(Exception):
            self.debug.settle_now(self.actor, 0, advance=1)
        with self.assertRaises(Exception):
            self.debug.settle_now(self.actor, self.debug.MAX_SETTLE_TIMES + 1,
                                  advance=1)

    # ------------------------------------------------------------ 其它
    def test_16_audit_written(self) -> None:
        self.debug.set_speed(self.actor, 1)
        rows = db.query_all(
            "SELECT action FROM audit_logs WHERE actor_name = 'dbg'"
            " ORDER BY id DESC LIMIT 5")
        self.assertTrue(any("时间加速" in (r["action"] or "") for r in rows))

    def test_17_timestamps_follow_virtual_clock(self) -> None:
        """时间加速后，新写入的时间戳必须跟着虚拟时间走。"""
        self.debug.step(self.actor, 120)
        stamp = db.now_str()
        virtual = self.clock.status()["virtual_time"]
        self.assertEqual(stamp, virtual)

    # ------------------------------------------------------------ 接口鉴权
    def test_18_debug_routes_require_admin(self) -> None:
        """走一遍真实的 HTTP 路由：非管理员 403，管理员 200。

        这条测试是为一个真实事故补的：管理员校验的辅助函数曾经被写成了
        自我递归，所有 /api/admin/* 一调就 RecursionError、连接被掐断。
        只测 service 层永远发现不了，必须从路由入口打进去。
        """
        from backend import security
        from backend.api.routes import router

        # 建一个真管理员（直接写库，避开 data/admin_password.txt）
        ts = db.now_str()
        pwd_hash, salt = security.hash_password("admin-test-123")
        with db.LOCK:
            with db.tx() as conn:
                cur = conn.execute(
                    "INSERT INTO users(username, display_name, password_hash, salt,"
                    " role, status, created_at, last_login_at)"
                    " VALUES('dbgadmin','调试管理员',?,?,'admin','active',?,?)",
                    (pwd_hash, salt, ts, ts))
                admin_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO accounts(user_id, cash, frozen_cash, initial_capital,"
                    " realized_pnl, total_fee, updated_at) VALUES(?,0,0,0,0,0,?)",
                    (admin_id, ts))

        admin_token = security.make_token(admin_id, "admin")
        user_token = security.make_token(self.uid, "trader")

        status, payload = router.dispatch(
            "GET", "/api/admin/debug", {}, {},
            {"Authorization": f"Bearer {admin_token}"})
        self.assertEqual(status, 200)
        self.assertIn("clock", payload)

        status, payload = router.dispatch(
            "GET", "/api/admin/debug", {}, {},
            {"Authorization": f"Bearer {user_token}"})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "need_admin")

        # 旧的统计接口也走同一个校验，顺手确认没被改坏
        status, _ = router.dispatch(
            "GET", "/api/admin/stats", {}, {},
            {"Authorization": f"Bearer {admin_token}"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
