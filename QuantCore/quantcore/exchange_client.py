"""SimMarket 币交所公共层：登录、自动开户、带重试的请求。

行情源和交易通道都连同一个交易所，所以登录逻辑抽到这里，
避免「行情登录一次、下单又登录一次、token 还不一样」这种重复和错乱。

约定：
    * 用户名密码留空时，自动用 quant_demo 这类默认账号；
    * 账号不存在且 auto_register=true 时自动开户，省掉手工注册；
    * token 失效（401）会自动重登一次再重试，不把错误甩给上层。
"""
from __future__ import annotations

import threading

from .utils import HttpError, http_json, safe_float, safe_int


class ExchangeClient:
    def __init__(self, conf: dict | None = None):
        conf = conf or {}
        self.base_url = str(conf.get("base_url") or "http://127.0.0.1:8810").rstrip("/")
        self.username = str(conf.get("username") or "quant_demo").strip() or "quant_demo"
        self.password = str(conf.get("password") or "quant_demo_2026").strip() or "quant_demo_2026"
        self.auto_register = bool(conf.get("auto_register", True))
        # 超时和重试次数来自配置文件，写错（非数字/负数/0）时用安全默认值兜底
        self.timeout = max(0.5, safe_float(conf.get("timeout"), 8.0))
        self.retries = min(5, max(0, safe_int(conf.get("retries"), 2)))

        self._token = ""
        self._lock = threading.RLock()
        self._user: dict = {}

    # ------------------------------------------------------------ 基础请求
    def _request(self, method: str, path: str, payload: dict | None = None,
                 auth: bool = True) -> dict:
        url = f"{self.base_url}{path}"
        # 需要身份但还没登录时先登录一次。公开接口（如行情）也会带上 token，
        # 交易所据此判断「这是管理员在看」还是「游客在看」。
        if auth and not self._token:
            self.login()
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            token = self._token if auth else ""
            try:
                return http_json(method, url, payload, token=token, timeout=self.timeout)
            except HttpError as exc:
                last_error = exc
                # token 过期：重登一次再试
                if auth and exc.status == 401 and attempt == 0:
                    try:
                        self.login(force=True)
                        continue
                    except HttpError:
                        pass
                # 连接类错误才重试；业务错误（400/403/404）重试也没用
                if exc.status == 0 and attempt < self.retries:
                    continue
                raise
        raise last_error or HttpError(0, "unknown", "请求失败")

    def get(self, path: str, auth: bool = True) -> dict:
        return self._request("GET", path, None, auth)

    def post(self, path: str, payload: dict | None = None, auth: bool = True) -> dict:
        return self._request("POST", path, payload or {}, auth)

    # ------------------------------------------------------------ 登录
    def login(self, force: bool = False) -> str:
        with self._lock:
            if self._token and not force:
                return self._token
            payload = {"username": self.username, "password": self.password}
            try:
                resp = self.post("/api/auth/login", payload, auth=False)
            except HttpError as exc:
                if exc.status in (401, 404) and self.auto_register:
                    resp = self.post("/api/auth/register", {
                        "username": self.username,
                        "password": self.password,
                        "display_name": "量化演示账户",
                    }, auth=False)
                else:
                    raise
            token = str(resp.get("token") or "")
            if not token:
                raise HttpError(500, "no_token", "交易所登录成功但没有返回 token")
            self._token = token
            self._user = resp.get("user") or {}
            return token

    def ensure(self) -> None:
        if not self._token:
            self.login()

    @property
    def user(self) -> dict:
        return dict(self._user)

    def health(self) -> dict:
        try:
            resp = self.get("/api/health", auth=False)
            return {"ok": True, "base_url": self.base_url,
                    "version": resp.get("version", ""), "detail": resp.get("detail", "")}
        except HttpError as exc:
            return {"ok": False, "base_url": self.base_url, "error": exc.message}
