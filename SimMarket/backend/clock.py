"""交易所时钟：虚拟时间 + 时间加速。

为什么交易所要管时间
--------------------
真实交易所的「现在」由市场决定。模拟盘如果只按本机时间走，
想验证一个需要跑几个月的策略就得真等几个月。

所以这里给时间加了一个「档位」：每个行情 tick 推进 N 虚拟分钟。
调到 60 分钟/tick，2 秒就过完一小时；量化系统那边接上这个时间，
跨日、当日盈亏、K 线时间轴全部跟着走，不会错位。

实现上只维护一个 offset（虚拟时间 - 真实时间）。
offset 一旦被 step 推进，之后每过一秒真实时间，虚拟时间也走一秒，
所以读出来的时间始终是连续递增的，不会跳来跳去。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from . import config

PRESETS = [
    {"label": "实时", "value": 0},
    {"label": "30×", "value": 1},
    {"label": "150×", "value": 5},
    {"label": "450×", "value": 15},
    {"label": "1800×", "value": 60},
]


class ExchangeClock:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._offset = 0.0          # 虚拟时间 - 真实时间（秒）
        self._step_minutes = 0.0    # 每个 tick 推进多少虚拟分钟
        self._ticks = 0

    # ------------------------------------------------------------ 读数
    def now(self) -> int:
        with self._lock:
            return int(time.time() + self._offset)

    def advance_tick(self) -> None:
        """行情引擎每跑一个 tick 调一次，按档位推进虚拟时间。"""
        with self._lock:
            self._ticks += 1
            if self._step_minutes > 0:
                self._offset += self._step_minutes * 60.0

    def seconds_per_tick(self) -> float:
        """一个 tick 代表多少「市场秒」，行情波动幅度按这个缩放。"""
        with self._lock:
            step = self._step_minutes * 60.0
        return max(config.TICK_INTERVAL, step)

    # ------------------------------------------------------------ 控制
    def set_speed(self, minutes: float) -> dict:
        minutes = max(0.0, min(config.MAX_STEP_MINUTES, float(minutes)))
        with self._lock:
            self._step_minutes = minutes
        return self.status()

    def step(self, minutes: float) -> dict:
        minutes = max(0.0, min(config.MAX_STEP_MINUTES, float(minutes)))
        with self._lock:
            self._offset += minutes * 60.0
        return self.status()

    def jump(self, at: str) -> dict:
        """跳到指定时间（UTC，YYYY-MM-DD HH:MM:SS）。"""
        text = (at or "").strip()
        target = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                target = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        if target is None:
            raise ValueError("时间格式应为 YYYY-MM-DD HH:MM:SS（UTC）")
        with self._lock:
            self._offset = target.timestamp() - time.time()
        return self.status()

    def reset(self) -> dict:
        with self._lock:
            self._offset = 0.0
            self._step_minutes = 0.0
        return self.status()

    # ------------------------------------------------------------ 状态
    def speed_ratio(self) -> float:
        with self._lock:
            step = self._step_minutes
        if step <= 0:
            return 1.0
        return round(step * 60.0 / config.TICK_INTERVAL, 1)

    def status(self) -> dict:
        now = self.now()
        ratio = self.speed_ratio()
        with self._lock:
            step = self._step_minutes
            ticks = self._ticks
        virtual = datetime.fromtimestamp(now, tz=timezone.utc)
        real = datetime.fromtimestamp(int(time.time()), tz=timezone.utc)
        accelerated = ratio > 1.5
        return {
            "available": True,
            "source": "market",
            "connected": True,
            "virtual_ts": now,
            "virtual_time": virtual.strftime("%Y-%m-%d %H:%M:%S"),
            "real_time": real.strftime("%Y-%m-%d %H:%M:%S"),
            "trading_day": virtual.strftime("%Y-%m-%d"),
            "accelerated": accelerated,
            "speed_label": f"{ratio:.0f}×" if accelerated else "实时",
            "speed_ratio": ratio,
            "step_minutes": step,
            "ticks": ticks,
            "presets": PRESETS,
            "limits": {"min": 0, "max": config.MAX_STEP_MINUTES},
            "note": ("行情每 2 秒推进一次，当前每个 tick 前进 "
                     f"{step:g} 虚拟分钟") if step > 0 else "按真实时间推进",
        }
