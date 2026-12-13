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
from ..services import (account_service, admin_service, market_service,
                        trading_service)
from .router import Request, Router

router = Router()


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
    if not req.is_admin:
        raise ApiError("需要管理员权限", 403, "need_admin")
    return admin_service.stats()


@router.get("/api/admin/users")
def admin_users(req: Request):
    if not req.is_admin:
        raise ApiError("需要管理员权限", 403, "need_admin")
    return {"items": admin_service.list_users()}


@router.post("/api/admin/adjust")
def admin_adjust(req: Request):
    if not req.is_admin:
        raise ApiError("需要管理员权限", 403, "need_admin")
    user_id = req.arg_int("user_id", 0)
    amount = req.arg_float("amount", 0.0)
    return admin_service.adjust_cash(req.user, user_id, amount,
                                     str(req.arg("remark", "") or ""))


@router.post("/api/admin/reset")
def admin_reset(req: Request):
    if not req.is_admin:
        raise ApiError("需要管理员权限", 403, "need_admin")
    user_id = req.arg_int("user_id", 0)
    return admin_service.reset_user(req.user, user_id)
