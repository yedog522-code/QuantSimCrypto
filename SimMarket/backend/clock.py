"""交易所时钟：虚拟时间 + 时间加速 + 暂停。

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

三个容易踩的坑，这里都提前堵上了
--------------------------------
1. **时间不能倒流**：手动跳转只允许向未来。往回跳会让新成交的时间戳
   比老成交还早，账本顺序全乱；要回到真实时间请用 reset()。
2. **暂停要真的停**：光停行情线程不够，时钟还在按真实秒往前爬，
   账本时间戳会继续涨。所以暂停时 now() 返回冻结那一刻的读数，
   恢复时把暂停时长补进 offset，时间接着走而不是「跳一下」。
3. **要有天花板**：加速档位开到最大时，一晚上能把虚拟时间推到几年后。
   这里限制虚拟时间最多领先真实时间 MAX_OFFSET_DAYS 天。

持久化
------
offset 与档位存在 settings 表里，重启后接着用（调试到一半重启不用重来）。
暂停状态**不**持久化：重启一律从「运行中」开始，免得第二天打开发现行情不动。
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timezone

from . import config

# 加速档位：value = 每个行情 tick 推进的虚拟分钟数
# 行情默认 2 秒一个 tick，所以 1 分钟/tick ≈ 30 倍速
PRESETS = [
    {"label": "实时", "value": 0},
    {"label": "30×", "value": 1},
    {"label": "150×", "value": 5},
    {"label": "450×", "value": 15},
    {"label": "1800×", "value": 60},
    {"label": "7200×", "value": 240},
]

STEP_MIN = 0.0
STEP_MAX = float(config.MAX_STEP_MINUTES)
ADVANCE_MAX = float(config.MAX_ADVANCE_MINUTES)
OFFSET_CAP = float(config.MAX_OFFSET_DAYS) * 86400.0

_SAVE_EVERY = 30          # 加速时每 N 个 tick 落盘一次 offset

_CURRENT: "ExchangeClock | None" = None


def current() -> "ExchangeClock | None":
    """当前进程里在用的时钟。db.now_str() 靠它把时间戳接到虚拟时间上。"""
    return _CURRENT


def _humanize(seconds: float) -> str:
    s = int(round(abs(seconds)))
    if s < 60:
        return f"{s} 秒"
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if mins and not days:
        parts.append(f"{mins} 分钟")
    return "".join(parts) or "0 秒"


class ExchangeClock:
    def __init__(self) -> None:
        global _CURRENT
        self._lock = threading.RLock()
        self._offset = 0.0          # 虚拟时间 - 真实时间（秒）
        self._step_minutes = 0.0    # 每个 tick 推进多少虚拟分钟
        self._ticks = 0
        self._paused = False
        self._paused_at = 0.0       # 暂停那一刻的真实时间戳
        self._ticks_since_save = 0
        self._loaded = False
        _CURRENT = self

    # ------------------------------------------------------------ 持久化
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        # 先读库、再拿锁：绝不能在持锁时访问数据库。
        # 反过来会和「持有数据库锁、同时要时间戳」的代码形成死锁。
        offset, step = 0.0, float(config.DEFAULT_STEP_MINUTES)
        try:
            from . import db
            offset = float(db.get_setting("clock_offset", "0") or 0)
            step = float(db.get_setting("clock_step_minutes",
                                        str(config.DEFAULT_STEP_MINUTES)) or 0)
        except Exception:              # 数据库还没建好就按真实时间跑
            pass
        with self._lock:
            if self._loaded:
                return
            self._offset = min(max(offset, 0.0), OFFSET_CAP)
            self._step_minutes = min(max(step, STEP_MIN), STEP_MAX)
            self._loaded = True

    @staticmethod
    def _write_settings(offset: float, step: float) -> None:
        """落盘。必须在锁外调用（见 _ensure_loaded 的注释）。"""
        try:
            from . import db
            db.set_setting("clock_offset", f"{offset:.1f}")
            db.set_setting("clock_step_minutes", f"{step:g}")
        except Exception:
            pass                       # 落盘失败不影响内存态，下次再试

    # ------------------------------------------------------------ 读数
    def now(self) -> int:
        """当前虚拟时间（Unix 秒）。暂停时返回冻结的读数。"""
        self._ensure_loaded()
        with self._lock:
            base = self._paused_at if self._paused else time.time()
            return int(base + self._offset)

    def now_str(self) -> str:
        return datetime.fromtimestamp(self.now(), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S")

    def today_str(self) -> str:
        return datetime.fromtimestamp(self.now(), tz=timezone.utc).strftime("%Y-%m-%d")

    def epoch(self) -> int:
        return self.now()

    def offset_seconds(self) -> float:
        self._ensure_loaded()
        with self._lock:
            return self._offset

    def step_minutes(self) -> float:
        self._ensure_loaded()
        with self._lock:
            return self._step_minutes

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def seconds_per_tick(self) -> float:
        """一个 tick 代表多少「市场秒」，行情波动幅度按这个缩放。"""
        self._ensure_loaded()
        with self._lock:
            step = self._step_minutes * 60.0
        return max(config.TICK_INTERVAL, step)

    # ------------------------------------------------------------ 推进
    def advance_tick(self) -> float:
        """行情引擎每跑一个 tick 调一次，按档位推进虚拟时间。

        返回本次推进的秒数（0 表示未加速，或时钟处于暂停）。
        """
        self._ensure_loaded()
        save = None
        with self._lock:
            self._ticks += 1
            if self._paused or self._step_minutes <= 0:
                return 0.0
            add = self._step_minutes * 60.0
            self._offset = min(self._offset + add, OFFSET_CAP)
            self._ticks_since_save += 1
            if self._ticks_since_save >= _SAVE_EVERY:
                self._ticks_since_save = 0
                save = (self._offset, self._step_minutes)
        if save:
            self._write_settings(*save)
        return add

    def step(self, minutes: float) -> float:
        """手动把虚拟时间向前推进 N 分钟（立即生效，不等 tick）。"""
        self._ensure_loaded()
        value = float(minutes)
        if not math.isfinite(value):
            raise ValueError("步进时长必须是有限数字")
        with self._lock:
            add = min(max(value, 0.0), ADVANCE_MAX) * 60.0
            room = OFFSET_CAP - self._offset
            if add > room:
                raise ValueError(
                    f"虚拟时间最多只能领先真实时间 {config.MAX_OFFSET_DAYS} 天，"
                    f"这次推进超出了 {_humanize(add - room)}")
            self._offset += add
            saved = (self._offset, self._step_minutes)
        self._write_settings(*saved)
        return add

    def jump(self, at: str) -> dict:
        """跳到指定时刻（UTC，YYYY-MM-DD HH:MM[:SS]）。只允许向未来。"""
        text = (at or "").strip().replace("T", " ")
        target = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M",
                    "%Y-%m-%d"):
            try:
                target = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        if target is None:
            raise ValueError("时间格式应为 2026-12-20 09:30（UTC）")

        delta_minutes = (target.timestamp() - self.now()) / 60.0
        if delta_minutes <= 0:
            raise ValueError("只能向未来跳转；要回到真实时间请用「回到实时」")
        if delta_minutes > ADVANCE_MAX:
            raise ValueError(
                f"单次跳转不能超过 {int(ADVANCE_MAX // 1440)} 天")
        self.step(delta_minutes)
        return self.status()

    def set_speed(self, minutes: float) -> dict:
        """设定每个 tick 推进的虚拟分钟数。0 = 实时。"""
        self._ensure_loaded()
        value = float(minutes)
        if not math.isfinite(value):
            raise ValueError("加速档位必须是有限数字")
        with self._lock:
            self._step_minutes = min(max(value, STEP_MIN), STEP_MAX)
            saved = (self._offset, self._step_minutes)
        self._write_settings(*saved)
        return self.status()

    def reset(self) -> dict:
        """回到真实时间，并关闭加速。"""
        self._ensure_loaded()
        with self._lock:
            self._offset = 0.0
            self._step_minutes = 0.0
            self._ticks_since_save = 0
            self._paused = False
            self._paused_at = 0.0
        self._write_settings(0.0, 0.0)
        return self.status()

    # ------------------------------------------------------------ 暂停
    def set_paused(self, paused: bool) -> dict:
        """冻结 / 恢复虚拟时间。

        冻结时 now() 停在暂停那一刻；恢复时把暂停期间流逝的真实秒数
        从 offset 里扣掉（offset = 虚拟 - 真实），这样 now() 从冻结那一刻
        无缝接着走，而不是把暂停时长算两遍突然往前跳一大段。
        （offset 不允许为负：实时档位下最多回到真实时间。）
        """
        self._ensure_loaded()
        saved = None
        with self._lock:
            want = bool(paused)
            if want == self._paused:
                return self.status()
            if want:
                self._paused_at = time.time()
                self._paused = True
            else:
                paused_for = max(0.0, time.time() - self._paused_at)
                self._offset = max(0.0, min(self._offset - paused_for, OFFSET_CAP))
                self._paused = False
                self._paused_at = 0.0
                saved = (self._offset, self._step_minutes)
        if saved:
            self._write_settings(*saved)
        return self.status()

    # ------------------------------------------------------------ 状态
    def speed_ratio(self) -> float:
        with self._lock:
            step = self._step_minutes
        if step <= 0:
            return 1.0
        return round(step * 60.0 / max(config.TICK_INTERVAL, 0.2), 1)

    def status(self) -> dict:
        self._ensure_loaded()
        now = self.now()
        with self._lock:
            step = self._step_minutes
            ticks = self._ticks
            offset = self._offset
            paused = self._paused
        ratio = self.speed_ratio()
        virtual = datetime.fromtimestamp(now, tz=timezone.utc)
        real = datetime.fromtimestamp(int(time.time()), tz=timezone.utc)
        accelerated = ratio > 1.5
        if paused:
            note = "行情已暂停：虚拟时间冻结，价格与结算都不再自动推进"
        elif step > 0:
            note = (f"行情每 {config.TICK_INTERVAL:g} 秒推进一次，"
                    f"每个 tick 前进 {step:g} 虚拟分钟")
        else:
            note = "按真实时间推进"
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
            "paused": paused,
            "offset_seconds": round(offset, 1),
            "offset_text": ("+" if offset > 0 else "") + _humanize(offset),
            "presets": PRESETS,
            "limits": {
                "min": STEP_MIN,
                "max": STEP_MAX,
                "max_advance_minutes": ADVANCE_MAX,
                "max_offset_days": config.MAX_OFFSET_DAYS,
            },
            "note": note,
        }
