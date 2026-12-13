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


def init_db() -> None:
    """建表。schema.sql 全是 IF NOT EXISTS，重复执行安全。"""
    with LOCK:
        conn = get_conn()
        with open(config.SCHEMA_PATH, "r", encoding="utf-8") as fh:
            conn.executescript(fh.read())


class tx:
    """事务上下文：正常提交，异常回滚。"""

    def __enter__(self) -> sqlite3.Connection:
        self._conn = get_conn()
        self._conn.execute("BEGIN IMMEDIATE")
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self._conn.execute("COMMIT")
        else:
            self._conn.execute("ROLLBACK")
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


def all_settings() -> dict:
    return {row["key"]: row["value"] for row in query_all("SELECT key, value FROM settings")}
