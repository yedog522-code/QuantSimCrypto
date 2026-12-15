"""账户服务：注册、登录、改密码、查询自己。"""
from __future__ import annotations

import sqlite3

from .. import config, db, security
from ..errors import ApiError
from . import trading_service


def _session_payload(user: dict) -> dict:
    """登录/注册成功后的统一返回结构：token + 公开用户信息 + 账户。"""
    return {
        "token": security.make_token(user["id"], user["role"]),
        "user": _public_user(user),
        "account": trading_service.get_account(user["id"]),
    }


def register(username: str, password: str, display_name: str = "") -> dict:
    try:
        username = security.validate_username(username)
        password = security.validate_password(password)
    except ValueError as exc:
        raise ApiError(str(exc), 400, "bad_param") from None

    if db.query_one("SELECT 1 FROM users WHERE username = ?", (username,)):
        raise ApiError("该用户名已被注册", 409, "duplicate_username")

    display = (display_name or username).strip()[:20]
    pwd_hash, salt = security.hash_password(password)
    ts = db.now_str()
    cap = config.INITIAL_CAPITAL

    try:
        with db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, salt, role,"
                " status, created_at, last_login_at) VALUES(?,?,?,?,'trader','active',?,?)",
                (username, display, pwd_hash, salt, ts, ts))
            uid = cur.lastrowid
            conn.execute(
                "INSERT INTO accounts(user_id, cash, frozen_cash, initial_capital,"
                " realized_pnl, total_fee, updated_at) VALUES(?,?,0,?,0,0,?)",
                (uid, cap, cap, ts))
            conn.execute(
                "INSERT INTO cash_flows(user_id, type, amount, balance, remark, created_at)"
                " VALUES(?,?,?,?,?,?)", (uid, "deposit", cap, cap, "开户初始资金", ts))
    except sqlite3.IntegrityError:
        # 并发注册同名用户：上面的查重和 INSERT 之间有窗口，靠唯一约束兜底
        raise ApiError("该用户名已被注册", 409, "duplicate_username") from None

    user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
    return _session_payload(user)


def login(username: str, password: str) -> dict:
    username = (username or "").strip()
    user = db.query_one("SELECT * FROM users WHERE username = ?", (username,))
    if not user or not security.verify_password(password or "", user["password_hash"],
                                                user["salt"]):
        raise ApiError("用户名或密码错误", 401, "bad_credentials")
    if user["status"] != "active":
        raise ApiError("账户已被冻结，请联系管理员", 403, "user_frozen")

    db.execute("UPDATE users SET last_login_at = ? WHERE id = ?",
               (db.now_str(), user["id"]))
    return _session_payload(user)


def me(user: dict) -> dict:
    return {
        "user": _public_user(user),
        "account": trading_service.get_account(user["id"]),
    }


def change_password(user: dict, old_password: str, new_password: str) -> dict:
    if not security.verify_password(old_password or "", user["password_hash"],
                                    user["salt"]):
        raise ApiError("原密码不正确", 400, "bad_credentials")
    try:
        new_password = security.validate_password(new_password)
    except ValueError as exc:
        raise ApiError(str(exc), 400, "bad_param") from None
    pwd_hash, salt = security.hash_password(new_password)
    db.execute("UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
               (pwd_hash, salt, user["id"]))
    return {"ok": True}


def _public_user(user: dict) -> dict:
    return {
        "id": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "created_at": user["created_at"],
        "last_login_at": user["last_login_at"],
    }
