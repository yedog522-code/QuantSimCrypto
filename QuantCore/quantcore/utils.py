"""通用工具：时间、日志、数值处理、简易 HTTP 客户端。

刻意只依赖标准库。少一个依赖，就少一个「在别人电脑上装不上」的理由。
"""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


# ---------------------------------------------------------------- 时间
def now_ts() -> int:
    return int(time.time())


def ts_to_str(ts: int | float) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def ts_to_day(ts: int | float) -> str:
    """UTC 交易日。

    币圈没有「收盘」，所以「一天」到底从哪算是个约定问题。
    这里统一用 UTC 零点：和交易所结算、资金费率的时间口径一致，
    也避免用户在东八区看到「今天」比交易所早 8 小时切换。
    """
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def ts_to_utc_str(ts: int | float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return ts_to_day(now_ts())


# ---------------------------------------------------------------- 数值
def safe_float(value, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    # NaN / inf 一律当默认值，避免污染下游计算
    return out if math.isfinite(out) else default


def safe_int(value, default: int = 0) -> int:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    try:
        return int(out)
    except (OverflowError, ValueError):
        return default


def round_to(value: float, digits: int = 2) -> float:
    return round(safe_float(value), digits)


def floor_step(qty: float, step: float) -> float:
    """按数量步长向下取整。

    币圈不是「整手」，但交易所有最小精度：BTC 通常 0.00001，DOGE 是 1。
    直接 round 会出现「想买 0.0123 结果被吃成 0.0124」这种超买，
    所以一律向下取整，宁可少买一点也不能超出预算。
    """
    step = safe_float(step, 0.0001)
    if step <= 0:
        step = 0.0001
    qty = safe_float(qty)
    if qty <= 0:
        return 0.0
    # 先放大再取整，规避浮点误差（0.3 / 0.1 = 2.9999999999999996）
    units = int(round(qty / step, 6) // 1)
    if units <= 0:
        return 0.0
    step_text = str(step)
    decimals = len(step_text.split(".")[-1]) if "." in step_text else 0
    return round(units * step, min(decimals + 2, 10))


def pct(a: float, b: float) -> float:
    """a 相对 b 的百分比变化。"""
    b = safe_float(b)
    return (safe_float(a) - b) / b if b else 0.0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def fmt_price(value: float) -> str:
    """价格按量级选精度：BTC 要 2 位，PEPE 要 10 位。

    统一用 .4f 会让 PEPE 显示成 0.0000，看起来像数据坏了。
    """
    price = safe_float(value)
    if price <= 0:
        return "0"
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:.4f}"
    if price >= 0.01:
        return f"{price:.6f}"
    return f"{price:.10f}".rstrip("0").rstrip(".")


def fmt_qty(value: float) -> str:
    """币量按量级缩写：9.4 亿个 PEPE 显示成 939.30M，比一长串数字好读。"""
    qty = safe_float(value)
    if qty <= 0:
        return "0"
    if qty >= 1e9:
        return f"{qty / 1e9:.2f}B"
    if qty >= 1e6:
        return f"{qty / 1e6:.2f}M"
    if qty >= 1e4:
        return f"{qty:,.0f}"
    if qty >= 1:
        return f"{qty:.4f}".rstrip("0").rstrip(".")
    return f"{qty:.8f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- 日志
class RingLog:
    """固定容量的环形日志，供前端轮询读取。线程安全。"""

    def __init__(self, capacity: int = 300):
        self._items: list[dict] = []
        self._cap = max(10, int(capacity))
        self._lock = threading.Lock()
        self._seq = 0

    def add(self, level: str, text: str, **extra) -> dict:
        with self._lock:
            self._seq += 1
            ts = now_ts()
            item = {
                "id": self._seq,
                "ts": ts,
                "time": ts_to_str(ts),
                "level": level,
                "text": text,
            }
            item.update(extra)
            self._items.append(item)
            if len(self._items) > self._cap:
                self._items = self._items[-self._cap:]
            return item

    def info(self, text: str, **extra) -> dict:
        return self.add("info", text, **extra)

    def warn(self, text: str, **extra) -> dict:
        return self.add("warn", text, **extra)

    def error(self, text: str, **extra) -> dict:
        return self.add("error", text, **extra)

    def trade(self, text: str, **extra) -> dict:
        return self.add("trade", text, **extra)

    def since(self, last_id: int) -> list[dict]:
        with self._lock:
            return [i for i in self._items if i["id"] > int(last_id or 0)]

    def all(self) -> list[dict]:
        with self._lock:
            return list(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# ---------------------------------------------------------------- HTTP 客户端
class HttpError(Exception):
    """对方接口返回的错误，带业务错误码，便于上层区分处理。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"[{status}] {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def http_json(method: str, url: str, payload: dict | None = None,
              token: str = "", timeout: float = 8.0) -> dict:
    """极简 JSON HTTP 客户端（标准库实现，无第三方依赖）。"""
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        code, message = "http_error", body[:200]
        try:
            parsed = json.loads(body)
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                code = err.get("code") or code
                message = err.get("message") or message
            elif isinstance(parsed, dict) and parsed.get("message"):
                message = parsed["message"]
        except Exception:
            pass
        raise HttpError(exc.code, str(code), str(message)) from None
    except urllib.error.URLError as exc:
        raise HttpError(0, "unreachable", f"无法连接 {url}（{exc.reason}）") from None

    if not body.strip():
        return {}
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        raise HttpError(200, "bad_json", f"返回内容不是合法 JSON：{body[:120]}") from None
    return parsed if isinstance(parsed, dict) else {"data": parsed}
