"""密码与 token。

密码用 PBKDF2-HMAC-SHA256 加盐存储，不存明文 —— 哪怕是模拟盘，
也不该养成「数据库里放明文密码」的坏习惯。

token 是自己签的 HMAC 串：`uid.role.exp.signature`。
没有引入 JWT 库，因为标准库 hmac + hashlib 已经够用，
多一个依赖就多一个装不上的理由。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time

from . import config

TOKEN_TTL = 7 * 24 * 3600
USERNAME_RE = re.compile(r"[a-zA-Z0-9_]{3,20}")
_SECRET_LOCK = threading.Lock()


def _secret() -> bytes:
    """读密钥；不存在就生成一个并落盘（重启后 token 依然有效）。

    加锁并先写临时文件再原子替换：多个线程同时首次访问时，
    不会各自生成不同的密钥，也不会读到写了一半的文件。
    """
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with _SECRET_LOCK:
        if os.path.exists(config.SECRET_PATH):
            with open(config.SECRET_PATH, "rb") as fh:
                data = fh.read().strip()
                if data:
                    return data
        data = base64.urlsafe_b64encode(secrets.token_bytes(32))
        tmp = config.SECRET_PATH + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, config.SECRET_PATH)
        return data


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 salt.encode("utf-8"), 120_000)
    return digest.hex(), salt


def verify_password(password: str, expected_hash: str, salt: str) -> bool:
    digest, _ = hash_password(password, salt)
    return hmac.compare_digest(digest, expected_hash)


def validate_username(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("用户名需为 3~20 位字母、数字或下划线")
    name = name.strip()
    if not USERNAME_RE.fullmatch(name):
        raise ValueError("用户名需为 3~20 位字母、数字或下划线")
    return name


def validate_password(password: str) -> str:
    if not isinstance(password, str):
        raise ValueError("密码格式不对")
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    if len(password) > 64:
        raise ValueError("密码最多 64 位")
    return password


def make_token(user_id: int, role: str) -> str:
    expires = int(time.time()) + TOKEN_TTL
    payload = f"{user_id}.{role}.{expires}"
    signature = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{signature}"


def parse_token(token: str) -> tuple[int, str] | None:
    """校验 token，返回 (user_id, role)；无效返回 None。"""
    parts = (token or "").split(".")
    if len(parts) != 4:
        return None
    uid, role, expires, signature = parts
    payload = f"{uid}.{role}.{expires}"
    expected = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        if int(expires) < time.time():
            return None
        return int(uid), role
    except ValueError:
        return None
