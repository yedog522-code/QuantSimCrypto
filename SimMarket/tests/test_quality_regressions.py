"""代码质量回归测试：覆盖本轮重构修复的边界问题与确定性缺陷。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, db, security  # noqa: E402
from backend.api.router import Request, Router  # noqa: E402
from backend.errors import ApiError  # noqa: E402
from backend.server import MAX_BODY_BYTES, ApiHandler  # noqa: E402


def setup_module_db() -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    config.DB_PATH = tmp.name
    config.SEED_KLINES = 120
    db._CONN = None
    return tmp.name


class DeterministicMatchingTest(unittest.TestCase):
    def test_take_ratio_is_stable_across_processes(self) -> None:
        from backend.services import trading_service as ts
        key = "123|0"
        expected = 0.6 + 0.4 * ((zlib.crc32(key.encode("utf-8")) % 1000) / 1000.0)
        self.assertAlmostEqual(ts._take_ratio(key), expected, places=9)
        self.assertAlmostEqual(ts._take_ratio(key), ts._take_ratio(key), places=9)

    def test_opening_order_classification(self) -> None:
        from backend.services.trading_service import _is_opening
        self.assertTrue(_is_opening("buy", "long"))
        self.assertTrue(_is_opening("sell", "short"))
        self.assertFalse(_is_opening("sell", "long"))
        self.assertFalse(_is_opening("buy", "short"))
        self.assertTrue(_is_opening("buy", None))

    def test_mark_price_falls_back_to_avg_cost(self) -> None:
        from backend.services.trading_service import _mark_price

        class _Market:
            def last_price(self, symbol):
                return 0.0

        row = {"last_price": 0.0, "symbol": "BTC/USDT", "avg_cost": 123.0}
        self.assertEqual(_mark_price(row, _Market()), 123.0)


class RouterRobustnessTest(unittest.TestCase):
    def test_arg_int_rejects_inf_without_crashing(self) -> None:
        req = Request("GET", "/x", {"limit": ["inf"]}, {}, {})
        self.assertEqual(req.arg_int("limit", 50), 50)
        req2 = Request("GET", "/x", {"limit": ["nan"]}, {}, {})
        self.assertEqual(req2.arg_int("limit", 50), 50)

    def test_unexpected_handler_error_becomes_json_500(self) -> None:
        router = Router()

        @router.get("/api/boom", auth=False)
        def boom(req):
            raise RuntimeError("boom")

        status, payload = None, None
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()):
            status, payload = router.dispatch("GET", "/api/boom", {}, {}, {})
        self.assertEqual(status, 500)
        self.assertEqual(payload["error"]["code"], "internal_error")


class _DummyHandler:
    def __init__(self, length: int):
        self.headers = {"Content-Length": str(length)}
        self.rfile = None


class ServerGuardTest(unittest.TestCase):
    def test_oversized_body_rejected(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            ApiHandler._read_body(_DummyHandler(MAX_BODY_BYTES + 1))
        self.assertEqual(ctx.exception.status, 413)


class SecurityTest(unittest.TestCase):
    def test_username_validation(self) -> None:
        self.assertEqual(security.validate_username(" demo_1 "), "demo_1")
        for bad in ("ab", "a" * 21, "中文名", "a b c", 123):
            with self.assertRaises(ValueError):
                security.validate_username(bad)

    def test_password_validation_rejects_non_string(self) -> None:
        for bad in (123456, None, ["abcdef"]):
            with self.assertRaises(ValueError):
                security.validate_password(bad)
        self.assertEqual(security.validate_password("secret1"), "secret1")

    def test_secret_generated_once_under_concurrency(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="sm-secret-")
        old_data_dir, old_secret_path = config.DATA_DIR, config.SECRET_PATH
        config.DATA_DIR = tmpdir
        config.SECRET_PATH = os.path.join(tmpdir, ".secret")
        try:
            results: list[bytes] = []
            lock = threading.Lock()

            def worker():
                value = security._secret()
                with lock:
                    results.append(value)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(results), 8)
            self.assertEqual(len(set(results)), 1)
            self.assertTrue(os.path.isfile(config.SECRET_PATH))
        finally:
            config.DATA_DIR, config.SECRET_PATH = old_data_dir, old_secret_path
            for name in os.listdir(tmpdir):
                os.unlink(os.path.join(tmpdir, name))
            os.rmdir(tmpdir)


class DebugInputTest(unittest.TestCase):
    def test_non_finite_numbers_rejected(self) -> None:
        from backend.services import debug_service
        for bad in ("nan", "inf", "-inf"):
            with self.assertRaises(ApiError) as ctx:
                debug_service._to_float(bad, "必须是数字")
            self.assertEqual(ctx.exception.status, 400)
            with self.assertRaises(ApiError):
                debug_service._to_int(bad, "必须是整数")


class OrderInputGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db_path = setup_module_db()
        from backend.clock import ExchangeClock
        from backend.market import MarketEngine
        from backend.runtime import RT
        from backend.services import account_service, trading_service

        cls.trading = trading_service
        db.init_db()
        cls.clock = ExchangeClock()
        cls.market = MarketEngine(cls.clock)
        RT.clock = cls.clock
        RT.market = cls.market
        cls.user = account_service.register("guarduser", "guard123", "边界测试")
        cls.uid = cls.user["user"]["id"]

    @classmethod
    def tearDownClass(cls) -> None:
        if db._CONN is not None:
            db._CONN.close()
            db._CONN = None
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    def test_duplicate_username_rejected(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.trading  # 确保类已初始化
            from backend.services import account_service
            account_service.register("guarduser", "guard123", "重复")
        self.assertEqual(ctx.exception.status, 409)

    def test_non_finite_qty_or_price_rejected(self) -> None:
        for payload in (
            {"symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": "nan"},
            {"symbol": "BTC/USDT", "side": "buy", "type": "market", "qty": "inf"},
            {"symbol": "BTC/USDT", "side": "buy", "type": "limit",
             "price": "inf", "qty": 0.01},
        ):
            with self.assertRaises(ApiError) as ctx:
                self.trading.place_order(self.uid, payload, self.market)
            self.assertEqual(ctx.exception.status, 400)


class DbTransactionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db_path = setup_module_db()
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        if db._CONN is not None:
            db._CONN.close()
            db._CONN = None
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    def test_tx_holds_global_lock_and_rolls_back(self) -> None:
        with self.assertRaises(RuntimeError):
            with db.tx() as conn:
                self.assertTrue(db.LOCK._is_owned())
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES('tx_probe', '1')")
                raise RuntimeError("rollback")
        self.assertFalse(db.LOCK._is_owned())
        row = db.query_one("SELECT value FROM settings WHERE key = 'tx_probe'")
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
