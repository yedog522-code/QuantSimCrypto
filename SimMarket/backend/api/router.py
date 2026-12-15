"""极简路由：装饰器注册 + 路径参数 + token 鉴权。

没有用 Flask/FastAPI，因为这个项目要求「零依赖、双击就能跑」。
一个 100 行的路由器足够支撑这个规模，而且出问题一眼能看懂。
"""
from __future__ import annotations

import json
import re
import traceback
from typing import Callable

from .. import db, security
from ..errors import ApiError

PARAM_RE = re.compile(r"\{(\w+)\}")


class Request:
    def __init__(self, method: str, path: str, query: dict, body: dict,
                 headers: dict):
        self.method = method
        self.path = path
        self.query = query
        self.body = body
        self.headers = headers
        self.params: dict[str, str] = {}
        self.user: dict | None = None
        self.token = ""

    # ------------------------------------------------------------ 参数
    def arg(self, name: str, default=None):
        if name in self.params:
            return self.params[name]
        if name in self.body:
            return self.body[name]
        if name in self.query:
            value = self.query[name]
            return value[0] if isinstance(value, list) else value
        return default

    def arg_int(self, name: str, default: int = 0) -> int:
        try:
            return int(float(self.arg(name, default)))
        except (TypeError, ValueError, OverflowError):
            return default

    def arg_float(self, name: str, default: float = 0.0) -> float:
        try:
            return float(self.arg(name, default))
        except (TypeError, ValueError):
            return default

    @property
    def uid(self) -> int:
        if not self.user:
            raise ApiError("请先登录", 401, "unauthorized")
        return int(self.user["id"])

    @property
    def is_admin(self) -> bool:
        return bool(self.user and self.user.get("role") == "admin")


class Route:
    def __init__(self, method: str, path: str, handler: Callable, auth: bool):
        self.method = method
        self.path = path
        self.handler = handler
        self.auth = auth
        pattern = PARAM_RE.sub(r"(?P<\1>[^/]+)", path)
        self.regex = re.compile("^" + pattern + "$")


class Router:
    def __init__(self) -> None:
        self.routes: list[Route] = []

    def _add(self, method: str, path: str, auth: bool):
        def decorator(fn):
            self.routes.append(Route(method, path, fn, auth))
            return fn
        return decorator

    def get(self, path: str, auth: bool = True):
        return self._add("GET", path, auth)

    def post(self, path: str, auth: bool = True):
        return self._add("POST", path, auth)

    # ------------------------------------------------------------ 分发
    def dispatch(self, method: str, path: str, query: dict, body: dict,
                 headers: dict) -> tuple[int, dict]:
        route = None
        match = None
        for item in self.routes:
            if item.method != method:
                continue
            found = item.regex.match(path)
            if found:
                route, match = item, found
                break

        if not route:
            return 404, {"error": {"code": "not_found", "message": f"接口不存在：{path}"}}

        req = Request(method, path, query, body, headers)
        req.params = match.groupdict() if match else {}

        if route.auth:
            token = self._token(headers)
            if not token:
                return 401, {"error": {"code": "unauthorized", "message": "请先登录"}}
            parsed = security.parse_token(token)
            if not parsed:
                return 401, {"error": {"code": "bad_token", "message": "登录已过期，请重新登录"}}
            uid, _role = parsed
            user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
            if not user:
                return 401, {"error": {"code": "no_user", "message": "用户不存在"}}
            if user["status"] != "active":
                return 403, {"error": {"code": "user_frozen", "message": "账户已被冻结"}}
            req.user = user
            req.token = token
        else:
            # 公开接口也认一下 token：带了就填 req.user，方便区分「管理员看」和「游客看」。
            # 例如行情时钟接口，游客能看到时间，管理员还能看到加速按钮该不该亮。
            token = self._token(headers)
            if token:
                parsed = security.parse_token(token)
                if parsed:
                    user = db.query_one("SELECT * FROM users WHERE id = ?", (parsed[0],))
                    if user and user["status"] == "active":
                        req.user = user
                        req.token = token

        try:
            result = route.handler(req)
        except ApiError as exc:
            return exc.status, {"error": {"code": exc.code, "message": exc.message}}
        except Exception:                 # 未预期异常：统一返回 JSON 500，不直接掐断连接
            traceback.print_exc()
            return 500, {"error": {"code": "internal_error",
                                   "message": "服务器内部错误"}}

        if isinstance(result, tuple):
            payload, status = result
            return status, payload
        return 200, result or {}

    @staticmethod
    def _token(headers: dict) -> str:
        raw = headers.get("Authorization") or headers.get("authorization") or ""
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return ""
