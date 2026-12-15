"""HTTP 服务：标准库实现，零第三方依赖。

对外提供两类内容：
    /api/*     REST 接口（JSON），前端和外部程序共用
    其余路径    前端静态文件

接口清单见 docs/INTEGRATION.md 的「HTTP 接口」一节。
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .. import config as cfg_mod
from .app import App, AppError

# ================================================================ 路由
Route = tuple[str, re.Pattern, str]

# 请求体大小上限（1 MB）：这个服务只接收短小的 JSON 指令，
# 不设上限的话一个超大 Content-Length 就能把内存吃满。
MAX_BODY_BYTES = 1024 * 1024


def _r(method: str, pattern: str, handler: str) -> Route:
    return method, re.compile("^" + pattern + "$"), handler


ROUTES: list[Route] = [
    _r("GET", r"/api/health", "health"),
    _r("GET", r"/api/config", "config"),
    _r("GET", r"/api/strategies", "strategies"),
    _r("GET", r"/api/strategies/catalog", "strategy_catalog"),
    _r("GET", r"/api/strategies/custom", "custom_list"),
    _r("POST", r"/api/strategies/custom/create", "custom_create"),
    _r("POST", r"/api/strategies/custom/update", "custom_update"),
    _r("POST", r"/api/strategies/custom/delete", "custom_delete"),
    _r("GET", r"/api/universe", "universe"),
    _r("GET", r"/api/state", "state"),
    _r("GET", r"/api/klines", "klines"),
    _r("GET", r"/api/depth", "depth"),
    _r("GET", r"/api/market/sentiment", "market_sentiment"),

    _r("POST", r"/api/session/start", "start"),
    _r("POST", r"/api/session/stop", "stop"),
    _r("POST", r"/api/session/pause", "pause"),
    _r("POST", r"/api/session/resume", "resume"),

    _r("POST", r"/api/orders/confirm", "confirm"),
    _r("POST", r"/api/orders/reject", "reject"),
    _r("POST", r"/api/orders/cancel", "cancel"),
    _r("POST", r"/api/orders/place", "place"),

    _r("POST", r"/api/backtest", "backtest"),
    _r("GET", r"/api/backtest/latest", "backtest_latest"),

    _r("POST", r"/api/source", "source"),

    # ---------------- 市场时间 / 时间加速（SimMarket 调试台） ----------------
    _r("GET", r"/api/market/clock", "market_clock"),
    _r("POST", r"/api/market/clock", "market_time"),
]


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "QuantCrypto/1.0"
    protocol_version = "HTTP/1.1"

    app: App = None  # 由 create_server 注入

    # ------------------------------------------------------------ 基础
    def log_message(self, fmt, *args):  # 静默访问日志，避免控制台刷屏
        return

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    # ------------------------------------------------------------ 分发
    def _route(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path.startswith("/api/"):
            self._handle_api(method, path, parse_qs(parsed.query))
        else:
            self._serve_static(path)

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise AppError("body_too_large", "请求体过大（上限 1 MB）", 413)
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise AppError("bad_json", "请求体不是合法 JSON") from None
        return data if isinstance(data, dict) else {"data": data}

    def _handle_api(self, method: str, path: str, query: dict) -> None:
        body = self._read_body() if method == "POST" else {}
        handler_name = None
        for route_method, pattern, name in ROUTES:
            if route_method != method:
                continue
            if pattern.match(path):
                handler_name = name
                break

        if not handler_name:
            self._send_json({"ok": False, "error": {
                "code": "not_found", "message": f"接口不存在：{path}"}}, 404)
            return

        try:
            payload = getattr(self, f"_h_{handler_name}")(body, query)
            self._send_json(payload)
        except AppError as exc:
            self._send_json({"ok": False, "error": {
                "code": exc.code, "message": exc.message}}, exc.status)
        except BrokenPipeError:
            return
        except Exception as exc:
            self._send_json({"ok": False, "error": {
                "code": "internal", "message": f"服务端错误：{exc}"}}, 500)

    # ------------------------------------------------------------ 各接口
    def _h_health(self, body, query):
        return self.app.health()

    def _h_config(self, body, query):
        return self.app.config_view()

    def _h_strategies(self, body, query):
        return {"ok": True, "items": self.app.strategies()}

    def _h_strategy_catalog(self, body, query):
        return self.app.custom_catalog()

    def _h_custom_list(self, body, query):
        return self.app.custom_list()

    def _h_custom_create(self, body, query):
        return self.app.custom_create(body)

    def _h_custom_update(self, body, query):
        key = str(body.get("key") or "").strip()
        if not key:
            raise AppError("bad_key", "缺少策略 key")
        return self.app.custom_update(key, body)

    def _h_custom_delete(self, body, query):
        key = str(body.get("key") or "").strip()
        if not key:
            raise AppError("bad_key", "缺少策略 key")
        return self.app.custom_delete(key)

    def _h_universe(self, body, query):
        return {"ok": True, "items": self.app.universe()}

    def _h_state(self, body, query):
        return self.app.state()

    def _h_klines(self, body, query):
        symbol = (query.get("symbol") or [""])[0]
        limit = (query.get("limit") or ["300"])[0]
        return self.app.klines(symbol, limit)

    def _h_depth(self, body, query):
        symbol = (query.get("symbol") or [""])[0]
        return self.app.depth(symbol)

    def _h_market_sentiment(self, body, query):
        return self.app.sentiment()

    def _h_start(self, body, query):
        return self.app.start_session(body)

    def _h_stop(self, body, query):
        return self.app.stop_session()

    def _h_pause(self, body, query):
        return self.app.pause_session()

    def _h_resume(self, body, query):
        return self.app.resume_session()

    def _order_id(self, body) -> int:
        try:
            return int(body.get("order_id") or body.get("id") or 0)
        except (TypeError, ValueError, OverflowError):
            raise AppError("bad_order", "委托编号不合法") from None

    def _h_confirm(self, body, query):
        return self.app.confirm_order(self._order_id(body))

    def _h_reject(self, body, query):
        return self.app.reject_order(self._order_id(body))

    def _h_cancel(self, body, query):
        return self.app.cancel_order(self._order_id(body))

    def _h_place(self, body, query):
        return self.app.manual_order(body)

    def _h_backtest(self, body, query):
        return self.app.run_backtest(body)

    def _h_backtest_latest(self, body, query):
        result = self.app.get_last_backtest()
        return {"ok": True, "result": result}

    def _h_source(self, body, query):
        kind = str(body.get("source") or "").strip() or None
        health = self.app.reload_source(kind)
        return {"ok": True, "source": health}

    def _h_market_clock(self, body, query):
        return self.app.market_clock()

    def _h_market_time(self, body, query):
        return self.app.market_time(body)

    # ------------------------------------------------------------ 静态文件
    def _serve_static(self, path: str) -> None:
        if path in ("/", "", "/index.html"):
            relative = "index.html"
        else:
            relative = path.lstrip("/")

        # 防目录穿越
        base = os.path.abspath(cfg_mod.FRONTEND_DIR)
        target = os.path.abspath(os.path.join(base, relative))
        if not target.startswith(base + os.sep) and target != base:
            self._send_text("403 Forbidden", 403)
            return

        if not os.path.isfile(target):
            self._send_text("404 Not Found", 404)
            return

        ctype, _ = mimetypes.guess_type(target)
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        try:
            with open(target, "rb") as fh:
                content = fh.read()
        except OSError:
            self._send_text("500 Internal Server Error", 500)
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(content)
        except BrokenPipeError:
            pass

    # ------------------------------------------------------------ 输出
    def _send_json(self, payload, status: int = 200) -> None:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            data = json.dumps({"ok": False, "error": {
                "code": "encode_error", "message": str(exc)}}).encode("utf-8")
            status = 500
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _send_text(self, text: str, status: int = 200) -> None:
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass


class QuantServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(app: App, host: str = "127.0.0.1", port: int = 8910) -> QuantServer:
    handler = type("BoundApiHandler", (ApiHandler,), {"app": app})
    return QuantServer((host, port), handler)


def serve(app: App, host: str = "127.0.0.1", port: int = 8910,
          open_browser: bool = False) -> None:
    server = create_server(app, host, port)
    url = f"http://{host}:{port}"

    print("=" * 58)
    print("  QuantCrypto 量化验证平台已启动")
    print(f"  打开浏览器访问： {url}")
    print("  按 Ctrl + C 停止服务")
    print("=" * 58)

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务…")
    finally:
        if app.engine and app.engine.running:
            app.engine.stop("服务关闭")
        server.shutdown()
        server.server_close()
        print("已停止。")
