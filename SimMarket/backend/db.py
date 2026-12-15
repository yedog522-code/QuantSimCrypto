"""SQLite 访问层。

为什么用单连接 + 全局锁：
    这个模拟盘是「一个人在自己电脑上玩」的规模，并发量约等于零。
    单连接省掉了连接池、事务重试、WAL 调优这些麻烦事，
    而且天然避免了「两个线程同时改余额」这种最要命的问题。

所有写操作都走 tx()，异常自动回滚。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

from . import config

LOCK = threading.RLock()
_CONN: sqlite3.Connection | None = None


def now_str() -> str:
    """当前「模拟市场时间」，由调试台的虚拟时钟决定（默认等于真实时间）。

    为什么不在各处直接写 datetime.now()：一旦调试台把时间加速或暂停，
    委托、成交、K 线、审计日志必须用同一根时间轴，否则「行情飞了、
    账本还停在昨天」，对账时根本看不出问题出在哪。

    时钟还没建好（建表、建管理员那几步）时退回真实时间。
    """
    try:
        from . import clock as clock_module
        current = clock_module.current()
        if current is not None:
            return current.now_str()
    except Exception:
        pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_conn() -> sqlite3.Connection:
    global _CONN
    if _CONN is None:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        _CONN = sqlite3.connect(config.DB_PATH, check_same_thread=False,
                                isolation_level=None)
        _CONN.row_factory = sqlite3.Row
        _CONN.execute("PRAGMA journal_mode=WAL")
        _CONN.execute("PRAGMA foreign_keys=ON")
    return _CONN


# 老库升级：schema.sql 里全是 CREATE TABLE IF NOT EXISTS，它不会给
# 「已经存在的表」补新列。所以新增字段必须在这里按 PRAGMA table_info
# 检查后 ALTER TABLE 补上（幂等，重复启动不会报错）。
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("accounts", "leverage", "REAL NOT NULL DEFAULT 1"),
    ("accounts", "debt", "REAL NOT NULL DEFAULT 0"),
    ("accounts", "total_interest", "REAL NOT NULL DEFAULT 0"),
    ("accounts", "last_interest_ts", "INTEGER NOT NULL DEFAULT 0"),
    ("asset_snapshots", "debt", "REAL NOT NULL DEFAULT 0"),
    ("orders", "direction", "TEXT NOT NULL DEFAULT 'long'"),
]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _COLUMN_MIGRATIONS:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()
        if not exists:
            continue
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db() -> None:
    """建表 + 给老库补新列。schema.sql 全是 IF NOT EXISTS，重复执行安全。"""
    with LOCK:
        conn = get_conn()
        with open(config.SCHEMA_PATH, "r", encoding="utf-8") as fh:
            conn.executescript(fh.read())
        _ensure_columns(conn)


class tx:
    """事务上下文：正常提交，异常回滚。

    整个事务期间持有全局 LOCK（RLock，可重入），保证单连接上
    不会出现「另一个线程的查询插进未提交事务中间」的情况。
    """

    def __enter__(self) -> sqlite3.Connection:
        LOCK.acquire()
        try:
            self._conn = get_conn()
            self._conn.execute("BEGIN IMMEDIATE")
        except Exception:
            LOCK.release()
            raise
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is None:
                self._conn.execute("COMMIT")
            else:
                self._conn.execute("ROLLBACK")
        finally:
            LOCK.release()
        return False


def query_all(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with LOCK:
        rows = get_conn().execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


def query_one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    with LOCK:
        row = get_conn().execute(sql, tuple(params)).fetchone()
    return dict(row) if row else None


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    """执行单条写语句，返回 lastrowid。"""
    with LOCK:
        cur = get_conn().execute(sql, tuple(params))
        return cur.lastrowid or 0


def scalar(sql: str, params: Iterable[Any] = (), default: Any = 0) -> Any:
    with LOCK:
        row = get_conn().execute(sql, tuple(params)).fetchone()
    if not row:
        return default
    value = row[0]
    return default if value is None else value


# ---------------------------------------------------------------- settings
def get_setting(key: str, default: str = "") -> str:
    row = query_one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    execute("INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def get_float(key: str, default: float = 0.0) -> float:
    try:
        return float(get_setting(key, str(default)) or default)
    except (TypeError, ValueError):
        return default


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(float(get_setting(key, str(default)) or default))
    except (TypeError, ValueError):
        return default


def get_bool(key: str, default: bool = True) -> bool:
    raw = (get_setting(key, "1" if default else "0") or "").strip().lower()
    return raw in ("1", "true", "on", "yes")


def all_settings() -> dict:
    return {row["key"]: row["value"] for row in query_all("SELECT key, value FROM settings")}
