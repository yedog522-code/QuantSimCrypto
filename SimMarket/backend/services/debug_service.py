"""调试台：把币交所变成可以拧时间的操作台。

只做五类事，全部面向「快速验证业务规则」：

  1. 时间控制 —— 播放/暂停、加速档位、步进、跳转、回到实时（见 backend/clock.py）
  2. 行情快进 —— 同步连跑 N 个 tick，瞬间制造价格波动与成交
  3. 结算     —— 立即结算 / 连过 N 个周期 / 切换触发方式与周期长度
  4. 状态快照 —— 虚拟时间、偏移、档位、引擎状态、各类计数
  5. 审计     —— 谁在什么时候拧了哪个旋钮

为什么不把按钮直接写进前端就算完
------------------------------
调试台的每个动作都会改变账本的前后关系（时间跳了、价格动了、快照写了）。
把它单独放一层，好处是：前端只是按钮，真正的边界检查（能不能往回跳、
一次最多跑多少 tick、最多结算几次）全在后端，改不了也绕不过。
"""
from __future__ import annotations

import math

from .. import clock as clock_module
from .. import config, db
from ..errors import ApiError
from . import admin_service, trading_service

MAX_TICKS_PER_CALL = 300
MAX_SETTLE_TIMES = 30


# ---------------------------------------------------------------- 内部
def _rt():
    """取运行时单例。放在函数里导入，避免 clock ↔ runtime 的循环依赖。"""
    from ..runtime import require_clock, require_market
    return require_clock(), require_market()


def _to_float(value, message: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ApiError(message, 400, "bad_param") from None
    if not math.isfinite(out):          # 拒绝 NaN / inf，避免把时钟参数写坏
        raise ApiError(message, 400, "bad_param")
    return out


def _to_int(value, message: str) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise ApiError(message, 400, "bad_param") from None


def _recent_audit(limit: int = 8) -> list[dict]:
    rows = db.query_all(
        "SELECT actor_name, action, detail, created_at FROM audit_logs"
        " ORDER BY id DESC LIMIT ?", (max(1, int(limit)),))
    return [{
        "actor": r["actor_name"] or "",
        "action": r["action"] or "",
        "detail": r["detail"] or "",
        "at": r["created_at"] or "",
    } for r in rows]


def _counters() -> dict:
    return {
        "users": db.scalar("SELECT COUNT(*) FROM users", default=0),
        "symbols": db.scalar("SELECT COUNT(*) FROM symbols", default=0),
        "open_orders": db.scalar(
            "SELECT COUNT(*) FROM orders WHERE status IN ('pending','partial')",
            default=0),
        "trades": db.scalar("SELECT COUNT(*) FROM trades", default=0),
        "klines": db.scalar("SELECT COUNT(*) FROM klines", default=0),
        "snapshots": db.scalar("SELECT COUNT(*) FROM asset_snapshots", default=0),
    }


# ---------------------------------------------------------------- 状态
def status() -> dict:
    clk, market = _rt()
    c = clk.status()
    e = market.status()
    return {
        "clock": c,
        "engine": {
            "running": e["running"],
            "paused": e["paused"],
            "ticks": e["ticks"],
            "interval": e["interval"],
            "last_tick_at": e["last_tick_at"],
            "last_error": e["last_error"],
        },
        "settle": {
            "mode": trading_service.settle_mode(),
            "period_hours": trading_service.settle_period_hours(),
            "options": config.SETTLE_PERIOD_OPTIONS,
            "current_period": trading_service.period_key(c["virtual_ts"]),
            "last_period": db.get_setting("last_settle_period", ""),
            "last_at": db.get_setting("last_settle_at", ""),
        },
        "presets": clock_module.PRESETS,
        "limits": {
            "max_ticks": MAX_TICKS_PER_CALL,
            "max_settle_times": MAX_SETTLE_TIMES,
            "max_advance_minutes": config.MAX_ADVANCE_MINUTES,
            "max_step_per_tick": config.MAX_STEP_MINUTES,
            "max_offset_days": config.MAX_OFFSET_DAYS,
        },
        "counters": _counters(),
        "recent_audit": _recent_audit(8),
    }


# ---------------------------------------------------------------- 时间控制
def set_speed(actor: dict, minutes) -> dict:
    value = _to_float(minutes, "加速档位必须是数字（每个 tick 推进的分钟数）")
    if value < 0 or value > config.MAX_STEP_MINUTES:
        raise ApiError(
            f"加速档位需在 0 ~ {config.MAX_STEP_MINUTES:g} 分钟/tick 之间",
            400, "bad_param")
    clk, _ = _rt()
    clk.set_speed(value)
    admin_service.audit(actor, "调试·时间加速",
                        f"{value:g} 分钟/tick（{clk.status()['speed_label']}）")
    return status()


def step(actor: dict, minutes) -> dict:
    value = _to_float(minutes, "步进时长必须是数字（分钟）")
    if value <= 0 or value > config.MAX_ADVANCE_MINUTES:
        raise ApiError(
            f"步进时长需在 1 ~ {config.MAX_ADVANCE_MINUTES} 分钟之间",
            400, "bad_param")
    clk, market = _rt()
    try:
        clk.step(value)
    except ValueError as exc:
        raise ApiError(str(exc), 400, "bad_target") from None
    # 时间被步进的同时，按同一套子步模型把这段虚拟时间的行情补出来
    market.simulate_elapsed()
    settled = _settle_after_advance()
    admin_service.audit(actor, "调试·时间步进",
                        f"+{value:g} 分钟 → {clk.status()['virtual_time']}")
    return {"settled": settled.get("settled", False),
            "period": settled.get("period", ""), "status": status()}


def jump_to(actor: dict, at: str) -> dict:
    raw = (at or "").strip()
    if not raw:
        raise ApiError("请先填写要跳转到的时间", 400, "bad_param")
    clk, market = _rt()
    try:
        clk.jump(raw)
    except ValueError as exc:
        raise ApiError(str(exc), 400, "bad_target") from None
    market.simulate_elapsed()
    settled = _settle_after_advance()
    admin_service.audit(actor, "调试·时间跳转",
                        f"{raw} → {clk.status()['virtual_time']}")
    return {"settled": settled.get("settled", False),
            "period": settled.get("period", ""), "status": status()}


def reset_clock(actor: dict) -> dict:
    clk, market = _rt()
    clk.reset()
    market.reset_clock_baseline()
    settled = _settle_after_advance()
    admin_service.audit(actor, "调试·回到实时", clk.status()["virtual_time"])
    return {"settled": settled.get("settled", False),
            "period": settled.get("period", ""), "status": status()}


def set_paused(actor: dict, paused) -> dict:
    value = str(paused).strip().lower() in ("1", "true", "on", "yes")
    _, market = _rt()
    market.set_paused(value)
    admin_service.audit(actor, "调试·行情暂停" if value else "调试·行情继续", "")
    return status()


def _settle_after_advance() -> dict:
    """时间被瞬移之后立刻补一次「该不该结算」的判断。

    这就是「事件驱动」那一档：手动步进、跳转、回到实时，都可能一口气
    跨过好几个周期，不能等下一个 tick 才发现。模式为手动时它是空操作。
    """
    try:
        return trading_service.auto_settle()
    except Exception:
        return {"settled": False, "period": ""}


# ---------------------------------------------------------------- 行情快进
def fast_forward(actor: dict, count) -> dict:
    n = _to_int(count, "tick 数量必须是整数")
    if n <= 0 or n > MAX_TICKS_PER_CALL:
        raise ApiError(f"tick 数量需在 1 ~ {MAX_TICKS_PER_CALL} 之间",
                       400, "bad_param")
    _, market = _rt()
    before = market.ticks
    done = market.fast_forward(n)
    admin_service.audit(actor, "调试·行情快进",
                        f"{done} tick（{before} → {market.ticks}）")
    return {"advanced": done, "ticks": market.ticks, "status": status()}


# ---------------------------------------------------------------- 结算
def settle_now(actor: dict, times=1, advance=0) -> dict:
    """结算。

    advance=0（默认）：立刻结算当前周期，不推进时间 —— 手动那一档。
    advance=1：连过 N 个周期，每跨一个周期强制结算一次 —— 用来堆资产曲线。
    """
    n = _to_int(times, "结算次数必须是整数")
    if n <= 0 or n > MAX_SETTLE_TIMES:
        raise ApiError(f"结算次数需在 1 ~ {MAX_SETTLE_TIMES} 之间", 400, "bad_param")
    step_forward = str(advance).strip().lower() in ("1", "true", "on", "yes")

    clk, market = _rt()
    periods: list[str] = []
    if step_forward:
        hours = trading_service.settle_period_hours()
        for _ in range(n):
            try:
                clk.step(hours * 60)
            except ValueError as exc:
                raise ApiError(str(exc), 400, "bad_target") from None
            # 每跨过一个周期，价格也按这段时间真实波动，快照才不会是一条平线
            market.simulate_elapsed()
            periods.append(trading_service.settle(force=True).get("period", ""))
    else:
        # 立即结算：当前周期写一条，次数没有意义，只做一次
        periods.append(trading_service.settle(force=True).get("period", ""))

    admin_service.audit(
        actor, "调试·批量结算" if step_forward else "调试·立即结算",
        f"{n} 次 → " + " / ".join(p for p in periods if p))
    return {"periods": periods, "status": status()}


def set_settle_config(actor: dict, mode=None, hours=None) -> dict:
    changed = []
    if mode is not None and str(mode).strip():
        value = str(mode).strip().lower()
        if value not in ("auto", "manual"):
            raise ApiError("结算模式只能是 auto（自动）或 manual（手动）",
                           400, "bad_param")
        db.set_setting("settle_mode", value)
        changed.append("模式=" + ("自动" if value == "auto" else "手动"))
    if hours is not None and str(hours).strip():
        value = _to_int(hours, "结算周期必须是整数小时")
        if value not in config.SETTLE_PERIOD_OPTIONS:
            raise ApiError(
                "结算周期只能是 " + " / ".join(str(h) for h in config.SETTLE_PERIOD_OPTIONS)
                + " 小时", 400, "bad_param")
        db.set_setting("settle_period_hours", str(value))
        changed.append(f"周期={value}h")
    if not changed:
        raise ApiError("没有要修改的结算设置", 400, "bad_param")
    admin_service.audit(actor, "调试·结算设置", "，".join(changed))
    return status()


def snapshots(limit: int = 30) -> list[dict]:
    rows = db.query_all(
        "SELECT s.user_id, s.period, s.day, s.total_asset, s.cash, s.frozen_cash,"
        " s.market_value, s.debt, s.pnl, s.created_at, u.username, u.display_name"
        " FROM asset_snapshots s LEFT JOIN users u ON u.id = s.user_id"
        " ORDER BY s.period DESC, s.user_id ASC LIMIT ?",
        (max(1, min(int(limit), 200)),))
    return [{
        "user_id": r["user_id"],
        "username": r["username"] or "",
        "display_name": r["display_name"] or "",
        "period": r["period"],
        "day": r["day"],
        "total_asset": round(float(r["total_asset"] or 0), 2),
        "cash": round(float(r["cash"] or 0), 2),
        "frozen_cash": round(float(r["frozen_cash"] or 0), 2),
        "market_value": round(float(r["market_value"] or 0), 2),
        "debt": round(float(r["debt"] or 0), 2),
        "pnl": round(float(r["pnl"] or 0), 2),
        "created_at": r["created_at"],
    } for r in rows]
