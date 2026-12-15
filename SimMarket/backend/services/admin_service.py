"""管理服务：建管理员、看全局统计、调时间、调资金。

这些接口只有 role=admin 能用。模拟盘也要有权限概念，
否则任何登录用户都能把时间拧到 1000 倍、把余额改成 1 个亿，
「交易验证」就失去意义了。
"""
from __future__ import annotations

import os
import secrets

from .. import config, db, security
from ..clock import ExchangeClock
from ..errors import ApiError

PASSWORD_FILE = os.path.join(config.DATA_DIR, "admin_password.txt")


def _admin_password() -> str:
    """管理员密码：配置里有就用配置，没有就随机生成并落盘。

    为什么不写死一个默认密码：仓库是公开的，固定密码等于门不上锁。
    首次启动打印一次，之后从 data/admin_password.txt 里能查到。
    """
    if config.ADMIN_PASSWORD:
        return config.ADMIN_PASSWORD
    if os.path.exists(PASSWORD_FILE):
        with open(PASSWORD_FILE, "r", encoding="utf-8") as fh:
            saved = fh.read().strip()
        if saved:
            return saved
    password = secrets.token_urlsafe(9)
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(PASSWORD_FILE, "w", encoding="utf-8") as fh:
        fh.write(password)
    return password


def ensure_admin() -> None:
    """首次启动创建管理员账号。已存在就跳过。"""
    row = db.query_one("SELECT * FROM users WHERE username = ?",
                       (config.ADMIN_USERNAME,))
    if row:
        if row["role"] != "admin":
            db.execute("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))
        return

    password = _admin_password()
    pwd_hash, salt = security.hash_password(password)
    ts = db.now_str()
    with db.LOCK:
        with db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, salt, role,"
                " status, created_at, last_login_at) VALUES(?,?,?,?,'admin','active',?,?)",
                (config.ADMIN_USERNAME, "管理员", pwd_hash, salt, ts, ts))
            uid = cur.lastrowid
            conn.execute(
                "INSERT INTO accounts(user_id, cash, frozen_cash, initial_capital,"
                " realized_pnl, total_fee, updated_at) VALUES(?,?,0,?,0,0,?)",
                (uid, config.INITIAL_CAPITAL, config.INITIAL_CAPITAL, ts))
    print(f"[SimMarket] 已创建管理员账号：{config.ADMIN_USERNAME} / {password}")
    print(f"           密码同时保存在 {PASSWORD_FILE}")


def audit(actor: dict, action: str, detail: str = "") -> None:
    """写一条审计日志：调试台拧了哪个旋钮，事后都能查。"""
    actor = actor or {}
    try:
        db.execute(
            "INSERT INTO audit_logs(actor_id, actor_name, action, detail, created_at)"
            " VALUES(?,?,?,?,?)",
            (actor.get("id"), actor.get("username", ""), action,
             detail or "", db.now_str()))
    except Exception:
        pass          # 审计失败不能把调试操作本身带崩


def stats() -> dict:
    users = db.scalar("SELECT COUNT(*) FROM users", default=0)
    orders = db.scalar("SELECT COUNT(*) FROM orders", default=0)
    trades = db.scalar("SELECT COUNT(*) FROM trades", default=0)
    turnover = db.scalar("SELECT COALESCE(SUM(amount),0) FROM trades", default=0.0)
    fee = db.scalar("SELECT COALESCE(SUM(fee),0) FROM trades", default=0.0)
    open_orders = db.scalar(
        "SELECT COUNT(*) FROM orders WHERE status IN ('pending','partial')", default=0)
    return {
        "users": users,
        "orders": orders,
        "open_orders": open_orders,
        "trades": trades,
        "turnover": round(float(turnover), 2),
        "fee": round(float(fee), 4),
    }


def list_users() -> list[dict]:
    """控制台「用户与资金」的数据源。

    口径必须和交易端 /api/account 完全一致
    --------------------------------------
    以前这里只查 accounts 表，把「持仓市值」漏掉了。后果是：
    账户一买币，现金从 10 万掉到 5 万，控制台就显示 5 万，
    而交易端显示的总资产还是 10 万 —— 同一个人、同一时刻、两个数，
    看上去就像「控制台数据没同步」。

    所以这里直接复用 trading_service.get_account() 做估值，
    现金、冻结、市值、总资产、盈亏全部同源，不再各算一套。
    """
    from . import trading_service

    rows = db.query_all(
        "SELECT u.id, u.username, u.display_name, u.role, u.status, u.created_at,"
        " a.cash, a.frozen_cash, a.initial_capital, a.realized_pnl, a.total_fee,"
        " a.leverage, a.debt, a.total_interest, a.updated_at"
        " FROM users u LEFT JOIN accounts a ON a.user_id = u.id ORDER BY u.id ASC")

    out = []
    for r in rows:
        item = {
            "id": r["id"],
            "username": r["username"],
            "display_name": r["display_name"],
            "role": r["role"],
            "status": r["status"],
            "created_at": r["created_at"],
            # 下面这些先按账户表兜底，后面能算准就用算出来的覆盖
            "cash": round(r["cash"] or 0, 2),
            "frozen_cash": round(r["frozen_cash"] or 0, 2),
            "initial_capital": round(r["initial_capital"] or 0, 2),
            "realized_pnl": round(r["realized_pnl"] or 0, 2),
            "total_fee": round(r["total_fee"] or 0, 4),
            "market_value": 0.0,
            "total_asset": round((r["cash"] or 0) + (r["frozen_cash"] or 0), 2),
            "total_pnl": 0.0,
            "total_pnl_pct": 0.0,
            "position_count": 0,
            "leverage": round(r["leverage"] or 1.0, 2),
            "debt": round(r["debt"] or 0.0, 2),
            "total_interest": round(r["total_interest"] or 0.0, 4),
            "updated_at": r["updated_at"] or r["created_at"],
        }
        try:
            acc = trading_service.get_account(r["id"])
        except ApiError:
            acc = None            # 账户行缺失时按兜底值展示，不让整张表挂掉
        if acc:
            item.update({
                "cash": acc["cash"],
                "frozen_cash": acc["frozen_cash"],
                "market_value": acc["market_value"],
                "total_asset": acc["total_asset"],
                "initial_capital": acc["initial_capital"],
                "total_pnl": acc["total_pnl"],
                "total_pnl_pct": acc["total_pnl_pct"],
                "realized_pnl": acc["realized_pnl"],
                "total_fee": acc["total_fee"],
                "position_count": acc["position_count"],
                "leverage": acc["leverage"],
                "debt": acc["debt"],
                "total_interest": acc["total_interest"],
                "updated_at": acc["updated_at"] or item["updated_at"],
            })
        out.append(item)
    return out


def adjust_cash(actor: dict, user_id: int, amount: float, remark: str = "") -> dict:
    """给账户加减资金。用于演示「爆仓后重新充值」这类场景。

    余额必须在事务里读：以前是先 query_one 读一次、再开事务写回去，
    两次点击挨得近就会互相覆盖，控制台看到的数和实际余额对不上。
    """
    amount = float(amount)
    if abs(amount) < 1e-9:
        raise ApiError("调整金额不能为 0", 400, "bad_amount")

    with db.LOCK:
        with db.tx() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                               (user_id,)).fetchone()
            if not row:
                raise ApiError("账户不存在", 404, "no_account")
            new_cash = row["cash"] + amount
            if new_cash < 0:
                raise ApiError("调整后可用资金为负，已拒绝", 400, "negative_cash")
            conn.execute("UPDATE accounts SET cash = ?, updated_at = ? WHERE user_id = ?",
                         (round(new_cash, 8), db.now_str(), user_id))
            conn.execute(
                "INSERT INTO cash_flows(user_id, type, amount, balance, remark, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (user_id, "adjust", amount, round(new_cash, 8),
                 remark or f"管理员 {actor['username']} 调整", db.now_str()))
            conn.execute(
                "INSERT INTO audit_logs(actor_id, actor_name, action, detail, created_at)"
                " VALUES(?,?,?,?,?)",
                (actor["id"], actor["username"], "adjust_cash",
                 f"user={user_id} amount={amount} remark={remark}", db.now_str()))

    return {"ok": True, "cash": round(new_cash, 2)}


def reset_user(actor: dict, user_id: int) -> dict:
    """把账户重置成开户状态：清持仓、清挂单、资金归位。"""
    with db.LOCK:
        with db.tx() as conn:
            account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                                   (user_id,)).fetchone()
            if not account:
                raise ApiError("账户不存在", 404, "no_account")
            conn.execute(
                "UPDATE orders SET status='cancelled', reject_reason='管理员重置账户',"
                " updated_at=? WHERE user_id=? AND status IN ('pending','partial')",
                (db.now_str(), user_id))
            conn.execute("DELETE FROM positions WHERE user_id = ?", (user_id,))
            conn.execute(
                "UPDATE accounts SET cash=?, frozen_cash=0, realized_pnl=0, total_fee=0,"
                " leverage=1, debt=0, total_interest=0, last_interest_ts=0,"
                " updated_at=? WHERE user_id=?",
                (account["initial_capital"], db.now_str(), user_id))
            conn.execute(
                "INSERT INTO audit_logs(actor_id, actor_name, action, detail, created_at)"
                " VALUES(?,?,?,?,?)",
                (actor["id"], actor["username"], "reset_user", f"user={user_id}",
                 db.now_str()))
    return {"ok": True}


def _settle_after_advance() -> None:
    """时间被拨动之后补一次「该不该结算」的判断。

    手动步进、跳转、快进都可能一口气跨过好几个结算周期，
    不能等下一个 tick 才发现。结算失败不能把时间控制本身带崩。
    """
    try:
        from . import trading_service
        trading_service.auto_settle()
    except Exception:
        pass


def _simulate_market() -> None:
    """时间被步进 / 跳转 / 快进后，让行情沿这段虚拟时间真实波动。

    以前这里只改时钟不改价格，结果「时间走了、价格没动」，
    K 线还被补成一片零振幅平线。模拟失败不能把时间控制本身带崩。
    """
    try:
        from ..runtime import RT
        market = RT.market
        if market is not None:
            market.simulate_elapsed()
    except Exception as exc:
        try:
            from ..runtime import RT
            if RT.market is not None:
                RT.market.last_error = f"{type(exc).__name__}: {exc}"
        except Exception:
            pass


def _reset_market_baseline() -> None:
    try:
        from ..runtime import RT
        market = RT.market
        if market is not None:
            market.reset_clock_baseline()
    except Exception:
        pass


def time_control(clock: ExchangeClock, payload: dict) -> dict:
    """旧版时间接口（QuantCrypto 在用）：始终返回 clock.status()。

    注意 clock.step() 返回的是「推进了多少秒」，不是状态，
    所以这里统一补一次 status()，别把 float 当字典用。
    步进 / 跳转 / 快进会同步模拟这段虚拟时间的行情波动（价格与 K 线 OHLC）。
    """
    action = str(payload.get("action") or "").strip()
    try:
        if action == "set_speed":
            return clock.set_speed(payload.get("minutes", 0))
        if action == "step":
            clock.step(payload.get("minutes", 60))
            _simulate_market()
            _settle_after_advance()
            return clock.status()
        if action == "jump":
            clock.jump(str(payload.get("at") or ""))
            _simulate_market()
            _settle_after_advance()
            return clock.status()
        if action == "reset":
            clock.reset()
            _reset_market_baseline()
            _settle_after_advance()
            return clock.status()
        if action == "fast_forward":
            raw_count = payload.get("count")
            count = 24 if raw_count in (None, "") else int(float(raw_count))
            if count <= 0 or count * 60 > config.MAX_ADVANCE_MINUTES:
                raise ApiError(
                    f"快进小时数需在 1 ~ {config.MAX_ADVANCE_MINUTES // 60} 之间",
                    400, "bad_param")
            clock.step(count * 60)
            _simulate_market()
            _settle_after_advance()
            return clock.status()
    except (ValueError, OverflowError) as exc:
        raise ApiError(str(exc), 400, "bad_param") from None
    raise ApiError("action 只能是 set_speed / step / jump / reset / fast_forward",
                   400, "bad_action")
