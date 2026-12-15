"""全部 HTTP 接口注册。

命名遵循一个朴素原则：路径按「谁的数据」分组，
    /api/auth/*      登录注册
    /api/market/*    公开行情（不需要登录）
    /api/orders      自己的委托
    /api/admin/*     管理员
"""
from __future__ import annotations

from ..errors import ApiError
from ..runtime import RT, require_clock, require_market
from ..services import (account_service, admin_service, debug_service,
                        market_service, sentiment_service, trading_service)
from .router import Request, Router

router = Router()


def _require_admin(req: Request) -> None:
    if not req.is_admin:
        raise ApiError("需要管理员权限", 403, "need_admin")


# ============================================================ 健康检查
@router.get("/api/health", auth=False)
def health(req: Request):
    market = require_market()
    return {
        "ok": True,
        "version": RT.version,
        "detail": "SimMarket 模拟币交所",
        "symbols": len(market.symbols()),
        "time": require_clock().now(),
    }


# ============================================================ 认证
@router.post("/api/auth/register", auth=False)
def register(req: Request):
    result = account_service.register(
        req.arg("username", ""), req.arg("password", ""),
        req.arg("display_name", ""))
    return result, 201


@router.post("/api/auth/login", auth=False)
def login(req: Request):
    return account_service.login(req.arg("username", ""), req.arg("password", ""))


@router.get("/api/auth/me")
def me(req: Request):
    return account_service.me(req.user)


@router.post("/api/auth/password")
def change_password(req: Request):
    return account_service.change_password(
        req.user, req.arg("old_password", ""), req.arg("new_password", ""))


# ============================================================ 行情
@router.get("/api/market/symbols", auth=False)
def symbols(req: Request):
    return {"version": RT.version, "items": market_service.symbols(require_market())}


@router.get("/api/market/quotes", auth=False)
def quotes(req: Request):
    return {"items": market_service.quotes(require_market(),
                                           req.arg("symbols", "") or "")}


@router.get("/api/market/quote", auth=False)
def quote(req: Request):
    symbol = str(req.arg("symbol", "") or "").strip()
    return market_service.quote(require_market(), symbol)


@router.get("/api/market/klines", auth=False)
def klines(req: Request):
    symbol = str(req.arg("symbol", "") or "").strip()
    return market_service.klines(require_market(), symbol, req.arg_int("limit", 300))


@router.get("/api/market/depth", auth=False)
def depth(req: Request):
    symbol = str(req.arg("symbol", "") or "").strip()
    return market_service.depth(require_market(), symbol)


@router.get("/api/market/overview", auth=False)
def overview(req: Request):
    return market_service.overview(require_market())


@router.get("/api/market/sentiment", auth=False)
def market_sentiment(req: Request):
    """市场情绪：涨跌家数、多空持仓比、恐慌贪婪指数（全部实时计算）。"""
    return {"ok": True, "sentiment": sentiment_service.compute(require_market())}


@router.get("/api/market/config", auth=False)
def market_config(req: Request):
    return market_service.trading_config()


# ============================================================ 交易所时间
@router.get("/api/market/clock", auth=False)
def clock_status(req: Request):
    status = require_clock().status()
    if req.user:
        status["admin"] = bool(req.is_admin)
    else:
        status["admin"] = False
    return status


@router.post("/api/market/clock")
def clock_control(req: Request):
    if not req.is_admin:
        raise ApiError("需要管理员账号才能调整时间", 403, "need_admin")
    status = admin_service.time_control(require_clock(), req.body)
    status["admin"] = True
    return {"ok": True, "status": status}


# ============================================================ 账户 / 交易
@router.get("/api/account")
def account(req: Request):
    return trading_service.get_account(req.uid)


@router.post("/api/account/leverage")
def set_leverage(req: Request):
    """调整账户杠杆倍数（1 ~ 100 倍，受维持保证金率约束）。杠杆只放大可开仓位，不改变账户权益。"""
    return trading_service.set_leverage(req.uid, req.arg("leverage", None))


@router.get("/api/orders")
def orders(req: Request):
    return {"items": trading_service.list_orders(req.uid, req.arg_int("limit", 50))}


@router.get("/api/orders/open")
def open_orders(req: Request):
    return {"items": trading_service.list_open_orders(req.uid)}


@router.post("/api/orders")
def place_order(req: Request):
    order = trading_service.place_order(req.uid, req.body, require_market())
    return {"ok": True, "order": order}, 201


@router.post("/api/orders/cancel")
def cancel_order(req: Request):
    order_id = req.arg_int("id", 0) or req.arg_int("order_id", 0)
    if order_id <= 0:
        raise ApiError("缺少委托编号", 400, "bad_order")
    return trading_service.cancel_order(req.uid, order_id)


@router.get("/api/trades")
def trades(req: Request):
    return {"items": trading_service.list_trades(req.uid, req.arg_int("limit", 60))}


# ============================================================ 管理员
@router.get("/api/admin/stats")
def admin_stats(req: Request):
    _require_admin(req)
    return admin_service.stats()


# ============================================================ 调试台（需管理员）
# 这一组是「拧时间」的操作台。所有动作都写审计日志，
# 边界检查（能不能往回跳、一次最多跑多少）都在 debug_service 里。
@router.get("/api/admin/debug")
def admin_debug_status(req: Request):
    _require_admin(req)
    return debug_service.status()


@router.post("/api/admin/debug/time")
def admin_debug_time(req: Request):
    _require_admin(req)
    action = str(req.arg("action") or "").strip()
    if action == "set_speed":
        return {"status": debug_service.set_speed(req.user, req.arg("minutes", 0))}
    if action == "step":
        return debug_service.step(req.user, req.arg("minutes", 60))
    if action == "jump":
        return debug_service.jump_to(req.user, str(req.arg("at") or ""))
    if action == "reset":
        return debug_service.reset_clock(req.user)
    raise ApiError("action 只能是 set_speed / step / jump / reset",
                   400, "bad_action")


@router.post("/api/admin/debug/pause")
def admin_debug_pause(req: Request):
    _require_admin(req)
    return {"status": debug_service.set_paused(req.user, req.arg("paused", 1))}


@router.post("/api/admin/debug/ticks")
def admin_debug_ticks(req: Request):
    _require_admin(req)
    return debug_service.fast_forward(req.user, req.arg("count", 1))


@router.post("/api/admin/debug/settle")
def admin_debug_settle(req: Request):
    _require_admin(req)
    return debug_service.settle_now(req.user, req.arg("times", 1),
                                    req.arg("advance", 0))


@router.post("/api/admin/debug/settle-config")
def admin_debug_settle_config(req: Request):
    _require_admin(req)
    return {"status": debug_service.set_settle_config(
        req.user, req.arg("mode"), req.arg("hours"))}


@router.get("/api/admin/debug/snapshots")
def admin_debug_snapshots(req: Request):
    _require_admin(req)
    return {"items": debug_service.snapshots(req.arg_int("limit", 30))}


@router.get("/api/admin/users")
def admin_users(req: Request):
    _require_admin(req)
    return {"items": admin_service.list_users()}


@router.post("/api/admin/adjust")
def admin_adjust(req: Request):
    _require_admin(req)
    user_id = req.arg_int("user_id", 0)
    amount = req.arg_float("amount", 0.0)
    return admin_service.adjust_cash(req.user, user_id, amount,
                                     str(req.arg("remark", "") or ""))


@router.post("/api/admin/reset")
def admin_reset(req: Request):
    _require_admin(req)
    user_id = req.arg_int("user_id", 0)
    return admin_service.reset_user(req.user, user_id)
