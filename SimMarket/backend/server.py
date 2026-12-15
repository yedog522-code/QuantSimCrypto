"""HTTP 服务 + 行情线程。

启动顺序很重要：
    1. 建表、建管理员
    2. 创建时钟与行情引擎（会加载/生成 K 线）
    3. 起行情线程（每 2 秒推进价格 + 撮合挂单）
    4. 开始接请求

行情线程和 HTTP 线程共享 market/clock，两边都用锁保护内部状态，
所以顺序反过来也不会崩，但会有一小段时间盘口是空的。
"""
from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import config, db
from .api.routes import router
from .clock import ExchangeClock
from .errors import ApiError
from .market import MarketEngine
from .runtime import RT
from .services import admin_service, trading_service

# 请求体大小上限（1 MB）：接口只接收短小 JSON，防止超大 Content-Length 吃满内存
MAX_BODY_BYTES = 1024 * 1024


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "SimMarket/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    # ------------------------------------------------------------ 方法
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    # ------------------------------------------------------------ 分发
    def _handle(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        body = {}
        if method == "POST":
            try:
                body = self._read_body()
            except ApiError as exc:
                self._send_json({"ok": False, "error": {
                    "code": exc.code, "message": exc.message}}, exc.status)
                return
        headers = {k: v for k, v in self.headers.items()}
        status, payload = router.dispatch(method, path, query, body, headers)

        if status >= 400:
            error = (payload or {}).get("error") or {
                "code": "error", "message": "请求失败"}
            out = {"ok": False, "error": error}
        else:
            out = payload if isinstance(payload, dict) else {"data": payload}
            out.setdefault("ok", True)
        self._send_json(out, status)

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError("请求体过大（上限 1 MB）", 413, "body_too_large")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {"data": data}

    # ------------------------------------------------------------ 静态文件
    def _serve_static(self, path: str) -> None:
        # /admin 是控制台（调试台 + 用户与资金），不带扩展名也能直接打开，
        # 这样地址栏里是干净的 http://127.0.0.1:8810/admin
        if path in ("/", "", "/index.html"):
            relative = "index.html"
        elif path.rstrip("/") in ("/admin", "/admin.html"):
            relative = "admin.html"
        else:
            relative = path.lstrip("/")

        base = os.path.abspath(config.FRONTEND_DIR)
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
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _send_json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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


class SimMarketServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- 行情线程
_stop_flag = threading.Event()


def _market_loop(market: MarketEngine) -> None:
    while not _stop_flag.is_set():
        try:
            # tick() 返回 False = 调试台把行情暂停了，这一轮什么都不做。
            # 暂停时连结算检查也跳过：时间都冻住了，不该再冒出新的结算周期。
            if market.tick():
                trading_service.accrue_interest()
                trading_service.tick_orders(market)
                trading_service.check_liquidations(market)
                trading_service.auto_settle()
        except Exception as exc:      # 单轮出错不能让行情停摆
            market.last_error = f"{type(exc).__name__}: {exc}"
            print(f"[SimMarket] 行情推进出错：{exc}")
        waited = 0.0
        while waited < config.TICK_INTERVAL and not _stop_flag.is_set():
            time.sleep(0.1)
            waited += 0.1


def bootstrap() -> tuple[ExchangeClock, MarketEngine]:
    db.init_db()
    admin_service.ensure_admin()
    clock = ExchangeClock()
    RT.clock = clock                 # 先挂上时钟，种子 K 线才会用虚拟时间
    market = MarketEngine(clock)
    RT.market = market
    return clock, market


def serve(host: str = config.HOST, port: int = config.PORT,
          open_browser: bool = False) -> None:
    # 清掉上一次运行可能留下的停止标记，保证同一进程里再次 serve() 也能正常跑
    _stop_flag.clear()
    clock, market = bootstrap()
    thread = threading.Thread(target=_market_loop, args=(market,),
                              name="simmarket-tick", daemon=True)
    thread.start()

    server = SimMarketServer((host, port), ApiHandler)
    url = f"http://{host}:{port}"
    print("=" * 58)
    print("  SimMarket 模拟币交所已启动")
    print(f"  交易终端： {url}")
    print(f"  管理员：   {config.ADMIN_USERNAME}"
          f"（密码见 data/admin_password.txt 或首次启动日志）")
    print("  调试台：   交易终端 →「调试台」标签（需管理员登录）")
    print("  按 Ctrl + C 停止服务")
    print("=" * 58)

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        _stop_flag.set()
        server.shutdown()
        server.server_close()
        print("已停止。")
