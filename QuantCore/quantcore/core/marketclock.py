"""市场时钟：让引擎跟着「交易所时间」走，而不是跟着本机时间走。

为什么需要它
------------
SimMarket 币交所的调试台可以把时间加速（每个 tick 推进若干虚拟分钟）。
加速之后，市场里可能几十秒就过完一天，而引擎如果还按本机时间判断「今天」，
就会出现这些错位：

    * 当日盈亏一直不归零（因为本机时间还没跨天）
    * 当日亏损熔断不会重置
    * 净值曲线的时间轴和行情对不上，图上看着像「没交易」

所以引擎统一从这里取时间：能拿到交易所时间就用交易所时间，拿不到（离线 mock、
CSV 回放、没配管理员账号）就退回本机时间，行为与接入前完全一致。

两个时间概念
------------
    now()   当前时刻（Unix 秒），用于日志、净值点、委托时间
    day()   当前交易日（UTC 日期），用于跨日归零与熔断重置

刷新策略
--------
调用方每轮 tick 调一次 refresh()，内部按 ttl 节流（默认 3 秒），
两次同步之间用「上次交易所时间 + 流逝的真实秒数」外推，误差不超过一个 tick。
"""
from __future__ import annotations

import threading
import time
from typing import Callable

from ..utils import safe_float, safe_int, ts_to_day


class MarketClock:
    def __init__(self, provider: Callable[[], dict] | None = None,
                 ttl: float = 3.0, enabled: bool = True):
        """provider: 无参可调用对象，返回交易所 clock() 那样的字典。"""
        self.provider = provider
        self.ttl = max(0.5, safe_float(ttl, 3.0))
        self.enabled = bool(enabled and provider is not None)

        self._lock = threading.RLock()
        self._info: dict = {}
        self._virtual_ts = 0.0      # 上次同步到的交易所时间
        self._synced_at = 0.0       # 同步那一刻的本机时间
        self._last_error = ""
        self._last_try = 0.0

    # ================================================================ 同步
    def refresh(self, force: bool = False) -> dict:
        """按需向数据源要一次交易所时间。失败不影响运行，沿用上一次的结果。"""
        if not self.enabled:
            return self._info
        now = time.time()
        with self._lock:
            if not force and now - self._last_try < self.ttl:
                return self._info
            self._last_try = now

        try:
            info = self._call_provider(force) or {}
        except Exception as exc:              # 行情源抖动不能把引擎带崩
            with self._lock:
                self._last_error = str(exc)
            return self._info

        virtual_ts = safe_float(info.get("virtual_ts"), 0.0)
        with self._lock:
            self._info = info
            self._last_error = ""
            if virtual_ts > 0:
                self._virtual_ts = virtual_ts
                self._synced_at = now
        return info

    def _call_provider(self, force: bool) -> dict:
        """向行情源要时间。支持 provider(force=True) 的数据源会绕过自己的缓存。"""
        if force:
            try:
                return self.provider(True) or {}
            except TypeError:
                pass
        return self.provider() or {}

    # ================================================================ 读数
    def now(self) -> int:
        with self._lock:
            if self._virtual_ts > 0 and self._synced_at > 0:
                return int(self._virtual_ts + (time.time() - self._synced_at))
        return int(time.time())

    def day(self) -> str:
        with self._lock:
            info = dict(self._info)
        trading_day = str(info.get("trading_day") or "").strip()
        if trading_day:
            return trading_day
        return ts_to_day(self.now())

    @property
    def accelerated(self) -> bool:
        with self._lock:
            return bool(self._info.get("accelerated"))

    @property
    def using_market_time(self) -> bool:
        with self._lock:
            return self._virtual_ts > 0

    def status(self) -> dict:
        """给 /api/state 用的快照。字段固定，前端按这个渲染。"""
        with self._lock:
            info = dict(self._info)
            using = self._virtual_ts > 0
            error = self._last_error

        if not self.enabled:
            return {
                "available": False,
                "source": "local",
                "accelerated": False,
                "speed_label": "实时",
                "speed_ratio": 1.0,
                "step_minutes": 0.0,
                "virtual_time": "",
                "trading_day": ts_to_day(self.now()),
                "note": "当前行情源不提供交易所时间，按本机时间运行",
            }

        if not using:
            return {
                "available": True,
                "source": "market",
                "connected": False,
                "accelerated": False,
                "speed_label": "未同步",
                "speed_ratio": 1.0,
                "step_minutes": 0.0,
                "virtual_time": "",
                "trading_day": ts_to_day(self.now()),
                "error": error,
                "note": "还没取到交易所时间，暂按本机时间运行",
            }

        return {
            "available": True,
            "source": "market",
            "connected": True,
            "admin": bool(info.get("admin")),
            "accelerated": bool(info.get("accelerated")),
            "speed_label": info.get("speed_label") or "实时",
            "speed_ratio": safe_float(info.get("speed_ratio"), 1.0),
            "step_minutes": safe_float(info.get("step_minutes"), 0.0),
            "offset_seconds": safe_float(info.get("offset_seconds"), 0.0),
            "virtual_time": info.get("virtual_time") or "",
            "real_time": info.get("real_time") or "",
            "trading_day": info.get("trading_day") or ts_to_day(self.now()),
            "ticks": safe_int(info.get("ticks"), 0),
            "market_open": True,           # 币圈 7×24，永远开着
            "presets": info.get("presets") or [],
            "limits": info.get("limits") or {},
            "note": info.get("note", ""),
            "error": error,
        }
