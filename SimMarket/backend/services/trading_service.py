"""交易服务：下单、撮合、撤单、账户与持仓。

撮合规则（模拟，但尽量贴近真实）
--------------------------------
    * 价格优先、时间优先：挂单按价格排，同价按时间排
    * 主动吃单按对手盘逐档成交，越吃越贵 —— 滑点由此产生
    * 挂单（maker）在价格回来时成交，成交价就是自己的挂单价，费率更低
    * 买不到全部就部分成交，剩下的继续挂；市价单吃不完直接作废
    * 下单先冻结资金 / 币量，成交后按实际金额结算，撤单释放冻结

为什么冻结
----------
不冻结的话，10 万块可以同时挂 10 张 10 万的买单，成交时才发现钱不够。
真实交易所都是先冻结再撮合，这里照做，顺带把「可用 / 冻结」两栏
显示给用户看，账目一目了然。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from .. import config, db
from ..errors import ApiError
from ..market import MarketEngine

LOCK = threading.RLock()

# 撮合时每个档位可成交的比例（60%~100%），让大单必然产生部分成交
TAKE_MIN = 0.6
TAKE_MAX = 1.0


# ---------------------------------------------------------------- 工具
def _round_qty(qty: float) -> float:
    return round(float(qty), 8)


def _clock_now() -> int:
    """当前虚拟市场时间的 epoch 秒；时钟还没建好时退回真实时间。"""
    try:
        from ..runtime import require_clock
        return int(require_clock().now())
    except Exception:
        return int(time.time())


def _fee(amount: float, liquidity: str) -> float:
    rate = config.MAKER_FEE if liquidity == "maker" else config.TAKER_FEE
    return round(max(0.0, amount) * rate, 8)


def _take_ratio(key: str) -> float:
    """稳定伪随机：同一张单在同一档的成交比例固定，便于复现。"""
    h = abs(hash(key)) % 1000
    return TAKE_MIN + (TAKE_MAX - TAKE_MIN) * (h / 1000.0)


def _match(side: str, qty: float, book: dict, limit: float = 0.0,
           liquidity: str = "taker", seed: str = "") -> tuple[list[dict], float]:
    """按盘口撮合，返回 (成交列表, 剩余数量)。"""
    levels = book.get("asks" if side == "buy" else "bids") or []
    remaining = qty
    fills: list[dict] = []
    for idx, level in enumerate(levels):
        if remaining <= 1e-12:
            break
        price = float(level["price"])
        if limit > 0:
            if side == "buy" and price > limit + 1e-12:
                break
            if side == "sell" and price < limit - 1e-12:
                break
        available = float(level["qty"]) * _take_ratio(f"{seed}|{idx}")
        take = min(remaining, available)
        if take <= 1e-12:
            continue
        fills.append({"price": price, "qty": _round_qty(take), "liquidity": liquidity})
        remaining = _round_qty(remaining - take)
    return fills, max(0.0, remaining)


# ---------------------------------------------------------------- 账户
def get_account(user_id: int) -> dict:
    account = db.query_one("SELECT * FROM accounts WHERE user_id = ?", (user_id,))
    if not account:
        raise ApiError("账户不存在", 404, "no_account")

    positions = db.query_all(
        "SELECT p.*, s.name, s.last_price FROM positions p"
        " LEFT JOIN symbols s ON s.symbol = p.symbol"
        " WHERE p.user_id = ? AND p.qty > 0 ORDER BY p.qty * s.last_price DESC",
        (user_id,))

    market_value = 0.0
    pos_out = []
    for row in positions:
        last = row["last_price"] or row["avg_cost"]
        value = round(last * row["qty"], 2)
        market_value += value
        cost = row["avg_cost"] * row["qty"]
        pos_out.append({
            "symbol": row["symbol"],
            "name": row["name"] or row["symbol"],
            "qty": _round_qty(row["qty"]),
            "available_qty": _round_qty(row["qty"] - row["frozen_qty"]),
            "frozen_qty": _round_qty(row["frozen_qty"]),
            "avg_cost": round(row["avg_cost"], 8),
            "last": round(last, 8),
            "market_value": value,
            "pnl": round(value - cost, 2),
            "pnl_pct": round((value / cost - 1) * 100, 2) if cost else 0.0,
        })

    # 用「按分取整后的分项」相加，保证界面上 总资产 = 可用 + 冻结 + 市值 - 负债 严格成立
    # （直接对未取整的合计 round 会出现 5000669.07 vs 5000669.06 这种 1 分钱差）
    cash_r = round(account["cash"], 2)
    frozen_r = round(account["frozen_cash"], 2)
    market_value = round(market_value, 2)
    debt_r = round(max(0.0, float(account.get("debt") or 0.0)), 2)
    leverage = max(1.0, float(account.get("leverage") or config.DEFAULT_LEVERAGE))
    total = round(cash_r + frozen_r + market_value - debt_r, 2)
    initial = account["initial_capital"] or 1.0
    # 保证金率 = 权益 / 持仓市值；没有持仓时无意义，返回 None
    margin_ratio = round(total / market_value * 100, 2) if market_value > 0 else None
    return {
        "cash": cash_r,
        "frozen_cash": frozen_r,
        "market_value": market_value,
        "total_asset": total,
        "initial_capital": round(account["initial_capital"], 2),
        "total_pnl": round(total - account["initial_capital"], 2),
        "total_pnl_pct": round((total / initial - 1) * 100, 2),
        "realized_pnl": round(account["realized_pnl"], 2),
        "total_fee": round(account["total_fee"], 4),
        "position_count": len(pos_out),
        "positions": pos_out,
        "updated_at": account["updated_at"],
        # ---------------- 杠杆（保证金）字段 ----------------
        "leverage": round(leverage, 2),
        "debt": debt_r,
        "total_interest": round(float(account.get("total_interest") or 0.0), 4),
        "margin_ratio": margin_ratio,
        # 可用现金按当前杠杆还能开出的名义仓位（不含手续费，仅作界面提示）
        "buying_power": round(cash_r * leverage, 2),
        "max_leverage": config.effective_max_leverage(),
        "max_order_notional": config.MAX_ORDER_NOTIONAL,
        "borrow_rate_daily": config.BORROW_RATE_DAILY,
        "maintenance_ratio": config.MAINTENANCE_MARGIN_RATIO,
    }


def _touch_account(conn, user_id: int) -> None:
    conn.execute("UPDATE accounts SET updated_at = ? WHERE user_id = ?",
                 (db.now_str(), user_id))


def _flow(conn, user_id: int, kind: str, amount: float, balance: float,
          ref_order: int | None, remark: str) -> None:
    conn.execute(
        "INSERT INTO cash_flows(user_id, type, amount, balance, ref_order_id,"
        " remark, created_at) VALUES(?,?,?,?,?,?,?)",
        (user_id, kind, round(amount, 8), round(balance, 8), ref_order,
         remark, db.now_str()))


def _repay_debt(conn, user_id: int) -> float:
    """用可用现金自动还款（卖出、撤单释放冻结、成交找零之后调用）。

    还款只是「现金↓、负债↓」同额变化，不改变总资产，但能少付利息。
    负债清零时把计息基准 last_interest_ts 归零，下次再借从新起点计息，
    否则会把「没欠钱的那段时间」也算成利息。
    """
    row = conn.execute("SELECT cash, debt FROM accounts WHERE user_id = ?",
                       (user_id,)).fetchone()
    if not row:
        return 0.0
    cash = float(row["cash"] or 0.0)
    debt = float(row["debt"] or 0.0)
    repay = min(cash, debt)
    if repay <= 1e-9:
        return 0.0
    new_cash = round(cash - repay, 8)
    new_debt = round(max(0.0, debt - repay), 8)
    if new_debt <= 1e-9:
        conn.execute(
            "UPDATE accounts SET cash=?, debt=0, last_interest_ts=0, updated_at=?"
            " WHERE user_id=?", (new_cash, db.now_str(), user_id))
    else:
        conn.execute(
            "UPDATE accounts SET cash=?, debt=?, updated_at=? WHERE user_id=?",
            (new_cash, new_debt, db.now_str(), user_id))
    _flow(conn, user_id, "repay", -repay, new_cash, None,
          f"自动还款 {repay:.2f} USDT")
    return repay


# ---------------------------------------------------------------- 杠杆
def set_leverage(user_id: int, leverage) -> dict:
    """设置账户杠杆倍数（1 ~ 有效上限，默认最高 100 倍）。

    降杠杆时检查当前持仓占用的保证金不能超过新杠杆允许的上限：
    3 倍杠杆满仓时权益只够 3 倍，不能直接调到 2 倍（会瞬间资不抵债），
    必须先减仓或还款。

    有效上限 = min(MAX_LEVERAGE, 1 / (2 × 维持保证金率))：
    初始保证金率必须至少是维持线的 2 倍，否则一开仓就触发强平。
    """
    try:
        value = float(leverage)
    except (TypeError, ValueError):
        raise ApiError("杠杆倍数必须是数字", 400, "bad_leverage") from None
    cap = config.effective_max_leverage()
    if value != value or value < 1 or value > cap + 1e-9:
        raise ApiError(f"杠杆倍数需在 1 ~ {cap:g} 倍之间",
                       400, "bad_leverage")
    value = round(value, 2)

    with LOCK, db.tx() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                               (user_id,)).fetchone()
        if not account:
            raise ApiError("账户不存在", 404, "no_account")
        debt = max(0.0, float(account["debt"] or 0.0))
        if debt > 1e-9 and value < float(account["leverage"] or 1.0):
            row = conn.execute(
                "SELECT COALESCE(SUM(p.qty * s.last_price), 0) FROM positions p"
                " JOIN symbols s ON s.symbol = p.symbol"
                " WHERE p.user_id = ? AND p.qty > 0", (user_id,)).fetchone()
            mv = float(row[0] or 0.0)
            equity = (float(account["cash"] or 0.0)
                      + float(account["frozen_cash"] or 0.0) + mv - debt)
            if mv > 0 and equity < mv / value - 1e-6:
                raise ApiError(
                    f"当前持仓按 {value:g} 倍杠杆需要保证金 {mv / value:,.2f} USDT，"
                    f"账户权益只有 {equity:,.2f}，请先减仓或还款再降杠杆",
                    400, "leverage_too_low")
        conn.execute("UPDATE accounts SET leverage = ?, updated_at = ? WHERE user_id = ?",
                     (value, db.now_str(), user_id))
    return {"ok": True, "leverage": value, "account": get_account(user_id)}


# ---------------------------------------------------------------- 下单
def place_order(user_id: int, payload: dict, market: MarketEngine) -> dict:
    symbol = str(payload.get("symbol") or "").strip()
    side = str(payload.get("side") or "").strip().lower()
    order_type = str(payload.get("type") or "limit").strip().lower()
    try:
        qty = _round_qty(float(payload.get("qty")))
    except (TypeError, ValueError):
        raise ApiError("数量格式不对", 400, "bad_qty") from None
    try:
        price = float(payload.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0

    if symbol not in config.SYMBOL_MAP:
        raise ApiError(f"不支持的交易对：{symbol}", 404, "bad_symbol")
    if side not in ("buy", "sell"):
        raise ApiError("买卖方向只能是 buy 或 sell", 400, "bad_side")
    if order_type not in ("limit", "market"):
        raise ApiError("委托类型只能是 limit 或 market", 400, "bad_type")
    if qty <= 0:
        raise ApiError("数量必须大于 0", 400, "bad_qty")
    if order_type == "limit" and price <= 0:
        raise ApiError("限价单必须填写价格", 400, "bad_price")

    last = market.last_price(symbol)
    if last <= 0:
        raise ApiError("该交易对暂时没有行情", 503, "no_price")

    ref_price = price if order_type == "limit" else last
    notional = ref_price * qty
    if notional < config.MIN_NOTIONAL:
        raise ApiError(f"单笔金额不能低于 {config.MIN_NOTIONAL:g} USDT", 400, "too_small")
    if notional > config.MAX_ORDER_NOTIONAL:
        raise ApiError(f"单笔金额不能超过 {config.MAX_ORDER_NOTIONAL:,.0f} USDT",
                       400, "too_large")

    with LOCK, db.tx() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                               (user_id,)).fetchone()
        if not account:
            raise ApiError("账户不存在", 404, "no_account")

        # ---------- 冻结 ----------
        frozen_amount = 0.0
        if side == "buy":
            leverage = max(1.0, float(account["leverage"] or config.DEFAULT_LEVERAGE))
            fee_est = notional * config.TAKER_FEE
            need = round(notional + fee_est, 8)
            # 自有保证金 = 名义金额 / 杠杆 + 手续费；不够就拒绝，不能拿借来的钱当保证金
            own_margin = notional / leverage + fee_est
            if account["cash"] + 1e-9 < own_margin:
                raise ApiError(
                    f"可用保证金不足：{leverage:g} 倍杠杆下本单需要保证金 "
                    f"{own_margin:,.2f} USDT（名义 {notional:,.2f} / {leverage:g} + 手续费），"
                    f"可用 {account['cash']:,.2f}；当前最多可开约 "
                    f"{account['cash'] * leverage:,.2f} USDT 名义仓位",
                    400, "insufficient_cash")
            # 自有现金不够全额时差额自动借入（计入负债）；还款在卖出/撤单时自动完成
            borrow = max(0.0, need - float(account["cash"]))
            old_debt = float(account["debt"] or 0.0)
            new_debt = round(old_debt + borrow, 8)
            new_cash = round(float(account["cash"]) + borrow - need, 8)
            last_ts = int(account["last_interest_ts"] or 0)
            if borrow > 1e-9 and old_debt <= 1e-9:
                last_ts = _clock_now()          # 新借款：从这一刻开始计息
            frozen_amount = need
            conn.execute(
                "UPDATE accounts SET cash = ?, frozen_cash = frozen_cash + ?, debt = ?,"
                " last_interest_ts = ?, updated_at = ? WHERE user_id = ?",
                (new_cash, frozen_amount, new_debt, last_ts, db.now_str(), user_id))
            if borrow > 1e-9:
                _flow(conn, user_id, "borrow", borrow, new_cash, None,
                      f"杠杆借入（{leverage:g}x）{borrow:.2f} USDT")
        else:
            pos = conn.execute(
                "SELECT * FROM positions WHERE user_id = ? AND symbol = ?",
                (user_id, symbol)).fetchone()
            available = (pos["qty"] - pos["frozen_qty"]) if pos else 0.0
            if available + 1e-9 < qty:
                raise ApiError(
                    f"可用持仓不足：需要 {qty:g}，可用 {max(0.0, available):g}",
                    400, "insufficient_position")
            if pos:
                conn.execute(
                    "UPDATE positions SET frozen_qty = frozen_qty + ?, updated_at = ?"
                    " WHERE id = ?", (qty, db.now_str(), pos["id"]))

        cur = conn.execute(
            "INSERT INTO orders(user_id, symbol, side, type, price, qty, filled_qty,"
            " avg_fill_price, filled_amount, fee, status, reject_reason, created_at,"
            " updated_at) VALUES(?,?,?,?,?,?,0,0,0,0,'pending','',?,?)",
            (user_id, symbol, side, order_type, round(ref_price, 8), qty,
             db.now_str(), db.now_str()))
        order_id = cur.lastrowid

        # ---------- 立即撮合（taker） ----------
        book = market.book(symbol)
        limit = price if order_type == "limit" else 0.0
        fills, remaining = _match(side, qty, book, limit, "taker", f"{order_id}")

        for fill in fills:
            _settle_fill(conn, user_id, order_id, symbol, side, fill,
                         frozen_amount / qty if qty else 0.0)

        filled_qty = sum(f["qty"] for f in fills)
        if filled_qty > 0:
            _update_order_progress(conn, order_id)

        # ---------- 收尾 ----------
        if order_type == "market":
            if filled_qty <= 0:
                _release_all(conn, user_id, order_id, symbol, side, qty, frozen_amount)
                conn.execute(
                    "UPDATE orders SET status='cancelled', reject_reason=?, updated_at=?"
                    " WHERE id=?", ("盘口深度不足，未能成交", db.now_str(), order_id))
            elif remaining > 1e-9:
                _release_all(conn, user_id, order_id, symbol, side, remaining,
                             frozen_amount * remaining / qty)
                conn.execute(
                    "UPDATE orders SET status='partial', reject_reason=?, updated_at=?"
                    " WHERE id=?", ("盘口深度不足，剩余部分作废", db.now_str(), order_id))
        else:
            if filled_qty >= qty - 1e-9:
                conn.execute("UPDATE orders SET status='filled', updated_at=? WHERE id=?",
                             (db.now_str(), order_id))
            elif filled_qty > 0:
                conn.execute("UPDATE orders SET status='partial', updated_at=? WHERE id=?",
                             (db.now_str(), order_id))

        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()

    return _order_dict(row)


def _update_order_progress(conn, order_id: int) -> None:
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    total = conn.execute(
        "SELECT COALESCE(SUM(qty),0) q, COALESCE(SUM(amount),0) a, COALESCE(SUM(fee),0) f"
        " FROM trades WHERE order_id = ?", (order_id,)).fetchone()
    filled = float(total["q"] or 0)
    amount = float(total["a"] or 0)
    fee = float(total["f"] or 0)
    avg = amount / filled if filled else 0.0
    status = row["status"]
    if filled >= row["qty"] - 1e-9:
        status = "filled"
    elif filled > 0:
        status = "partial"
    conn.execute(
        "UPDATE orders SET filled_qty=?, avg_fill_price=?, filled_amount=?, fee=?,"
        " status=?, updated_at=? WHERE id=?",
        (_round_qty(filled), round(avg, 8), round(amount, 8), round(fee, 8),
         status, db.now_str(), order_id))


def _settle_fill(conn, user_id: int, order_id: int, symbol: str, side: str,
                 fill: dict, frozen_per_unit: float) -> None:
    """结算一笔成交：改资金、改持仓、记流水、记成交。"""
    price = float(fill["price"])
    qty = float(fill["qty"])
    amount = price * qty
    fee = _fee(amount, fill.get("liquidity", "taker"))

    account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                           (user_id,)).fetchone()

    if side == "buy":
        # 下单时钱已经从「可用」挪到「冻结」，成交只能从冻结里扣。
        # 如果实际成交价优于挂单价，冻结多出来的部分要退回可用；
        # 如果成交价更差（市价单吃穿深度），差额从可用里补。
        release = frozen_per_unit * qty
        pay = amount + fee
        diff = release - pay
        cash = account["cash"] + diff
        frozen = max(0.0, account["frozen_cash"] - release)
        debt = float(account["debt"] or 0.0)
        if cash < -1e-6:
            leverage = max(1.0, float(account["leverage"] or config.DEFAULT_LEVERAGE))
            if leverage > 1.0:
                # 市价单实际成交价高于下单参考价（吃卖盘），差额自动借入
                debt += -cash
                cash = 0.0
            else:
                raise ApiError("资金不足，成交失败", 400, "insufficient_cash")
        conn.execute(
            "UPDATE accounts SET cash=?, frozen_cash=?, debt=?, total_fee=total_fee+?,"
            " updated_at=? WHERE user_id=?",
            (round(cash, 8), round(frozen, 8), round(debt, 8), fee, db.now_str(), user_id))
        _flow(conn, user_id, "buy", -pay, cash, order_id,
              f"买入 {symbol} {qty:g} @ {price:g}")

        pos = conn.execute("SELECT * FROM positions WHERE user_id=? AND symbol=?",
                           (user_id, symbol)).fetchone()
        if pos:
            new_qty = pos["qty"] + qty
            new_cost = (pos["avg_cost"] * pos["qty"] + amount + fee) / new_qty
            conn.execute(
                "UPDATE positions SET qty=?, avg_cost=?, updated_at=? WHERE id=?",
                (_round_qty(new_qty), round(new_cost, 8), db.now_str(), pos["id"]))
        else:
            conn.execute(
                "INSERT INTO positions(user_id, symbol, qty, frozen_qty, avg_cost,"
                " realized_pnl, opened_at, updated_at) VALUES(?,?,?,0,?,0,?,?)",
                (user_id, symbol, _round_qty(qty), round((amount + fee) / qty, 8),
                 db.now_str(), db.now_str()))
    else:
        cash = account["cash"] + amount - fee
        conn.execute(
            "UPDATE accounts SET cash=?, total_fee=total_fee+?,"
            " realized_pnl=realized_pnl+?, updated_at=? WHERE user_id=?",
            (round(cash, 8), fee, 0.0, db.now_str(), user_id))
        _flow(conn, user_id, "sell", amount - fee, cash, order_id,
              f"卖出 {symbol} {qty:g} @ {price:g}")

        pos = conn.execute("SELECT * FROM positions WHERE user_id=? AND symbol=?",
                           (user_id, symbol)).fetchone()
        if not pos:
            raise ApiError("持仓记录丢失，无法卖出", 500, "position_lost")
        realized = (price - pos["avg_cost"]) * qty - fee
        new_qty = max(0.0, pos["qty"] - qty)
        conn.execute(
            "UPDATE positions SET qty=?, frozen_qty=MAX(0, frozen_qty - ?),"
            " realized_pnl=realized_pnl+?, updated_at=? WHERE id=?",
            (_round_qty(new_qty), qty, round(realized, 8), db.now_str(), pos["id"]))
        conn.execute(
            "UPDATE accounts SET realized_pnl = realized_pnl + ? WHERE user_id = ?",
            (round(realized, 8), user_id))

    conn.execute(
        "INSERT INTO trades(order_id, user_id, symbol, side, price, qty, amount, fee,"
        " liquidity, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (order_id, user_id, symbol, side, price, _round_qty(qty),
         round(amount, 8), fee, fill.get("liquidity", "taker"), db.now_str()))

    # 成交找零 / 卖出回款后，有负债就先还债（不改变权益，只减少利息）
    _repay_debt(conn, user_id)


def _release_all(conn, user_id: int, order_id: int, symbol: str, side: str,
                 qty: float, frozen_amount: float) -> None:
    """订单结束时释放剩余冻结。"""
    if side == "buy":
        if frozen_amount > 0:
            conn.execute(
                "UPDATE accounts SET cash = cash + ?,"
                " frozen_cash = MAX(0, frozen_cash - ?), updated_at = ? WHERE user_id = ?",
                (round(frozen_amount, 8), round(frozen_amount, 8),
                 db.now_str(), user_id))
            # 买单撤销 / 未成交部分释放出来的钱，先拿去还杠杆借款
            _repay_debt(conn, user_id)
    else:
        if qty > 0:
            conn.execute(
                "UPDATE positions SET frozen_qty = MAX(0, frozen_qty - ?),"
                " updated_at = ? WHERE user_id = ? AND symbol = ?",
                (_round_qty(qty), db.now_str(), user_id, symbol))


# ---------------------------------------------------------------- 挂单撮合
def tick_orders(market: MarketEngine) -> None:
    """行情每推进一次，就检查一遍挂单能不能成交。

    这一步是「模拟撮合」的关键：没有它，限价单永远只是挂着不动。
    """
    open_orders = db.query_all(
        "SELECT * FROM orders WHERE status IN ('pending','partial') AND type='limit'"
        " ORDER BY created_at ASC, id ASC LIMIT 200")
    if not open_orders:
        return

    for order in open_orders:
        symbol = order["symbol"]
        book = market.book(symbol)
        remaining = order["qty"] - order["filled_qty"]
        if remaining <= 1e-9:
            continue

        with LOCK, db.tx() as conn:
            fresh = conn.execute("SELECT * FROM orders WHERE id = ?",
                                 (order["id"],)).fetchone()
            if not fresh or fresh["status"] not in ("pending", "partial"):
                continue
            fills, left = _match(fresh["side"], remaining, book, fresh["price"],
                                 "maker", f"t{fresh['id']}")
            if not fills:
                continue

            # 挂单成交时按自己的挂单价冻结额度释放（买入）
            frozen_per_unit = 0.0
            if fresh["side"] == "buy":
                frozen_per_unit = fresh["price"] * (1 + config.TAKER_FEE)

            for fill in fills:
                _settle_fill(conn, fresh["user_id"], fresh["id"], symbol,
                             fresh["side"], fill, frozen_per_unit)
            _update_order_progress(conn, fresh["id"])

            updated = conn.execute("SELECT * FROM orders WHERE id = ?",
                                   (fresh["id"],)).fetchone()
            if updated["filled_qty"] >= updated["qty"] - 1e-9:
                conn.execute(
                    "UPDATE orders SET status='filled', updated_at=? WHERE id=?",
                    (db.now_str(), fresh["id"]))
                if fresh["side"] == "buy":
                    leftover = fresh["price"] * (1 + config.TAKER_FEE) * left
                    _release_all(conn, fresh["user_id"], fresh["id"], symbol,
                                 "buy", left, leftover)
            else:
                conn.execute(
                    "UPDATE orders SET status='partial', updated_at=? WHERE id=?",
                    (db.now_str(), fresh["id"]))


# ---------------------------------------------------------------- 撤单
def cancel_order(user_id: int, order_id: int) -> dict:
    with LOCK, db.tx() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?",
                           (order_id, user_id)).fetchone()
        if not row:
            raise ApiError("委托不存在", 404, "no_order")
        if row["status"] not in ("pending", "partial"):
            raise ApiError("该委托已结束，无法撤销", 400, "not_cancellable")

        remaining = row["qty"] - row["filled_qty"]
        if row["side"] == "buy":
            frozen = row["price"] * (1 + config.TAKER_FEE) * remaining
            _release_all(conn, user_id, order_id, row["symbol"], "buy", remaining, frozen)
        else:
            _release_all(conn, user_id, order_id, row["symbol"], "sell", remaining, 0.0)

        status = "partial" if row["filled_qty"] > 0 else "cancelled"
        conn.execute(
            "UPDATE orders SET status=?, reject_reason=?, updated_at=? WHERE id=?",
            (status, "用户撤单", db.now_str(), order_id))
        updated = conn.execute("SELECT * FROM orders WHERE id = ?",
                               (order_id,)).fetchone()
    return {"ok": True, "order": _order_dict(updated),
            "cancelled_qty": _round_qty(remaining)}


# ---------------------------------------------------------------- 查询
def _order_dict(row) -> dict:
    filled = float(row["filled_qty"] or 0)
    return {
        "id": row["id"],
        "symbol": row["symbol"],
        "side": row["side"],
        "type": row["type"],
        "price": round(float(row["price"]), 8),
        "qty": _round_qty(row["qty"]),
        "filled_qty": _round_qty(filled),
        "avg_fill_price": round(float(row["avg_fill_price"] or 0), 8),
        "filled_amount": round(float(row["filled_amount"] or 0), 8),
        "fee": round(float(row["fee"] or 0), 8),
        "status": row["status"],
        "reject_reason": row["reject_reason"] or "",
        "remaining": _round_qty(row["qty"] - filled),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_orders(user_id: int, limit: int = 50) -> list[dict]:
    rows = db.query_all(
        "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, max(1, int(limit))))
    return [_order_dict(r) for r in rows]


def list_open_orders(user_id: int) -> list[dict]:
    rows = db.query_all(
        "SELECT * FROM orders WHERE user_id = ? AND status IN ('pending','partial')"
        " ORDER BY id DESC", (user_id,))
    return [_order_dict(r) for r in rows]


def list_trades(user_id: int, limit: int = 60) -> list[dict]:
    rows = db.query_all(
        "SELECT * FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, max(1, int(limit))))
    return [{
        "id": r["id"],
        "order_id": r["order_id"],
        "symbol": r["symbol"],
        "side": r["side"],
        "price": round(r["price"], 8),
        "qty": _round_qty(r["qty"]),
        "amount": round(r["amount"], 2),
        "fee": round(r["fee"], 8),
        "liquidity": r["liquidity"],
        "created_at": r["created_at"],
    } for r in rows]


def account_snapshot(user_id: int) -> dict:
    return get_account(user_id)


# ---------------------------------------------------------------- 杠杆：计息与强平
def accrue_interest(now: int | None = None) -> int:
    """按虚拟时间给有负债的账户计息（利息计入负债，复利）。

    由行情线程每个 tick 调用；时间加速 / 快进时 elapsed 会跟着变大，
    所以 600 倍速下利息也是按虚拟时间走的 —— 不会出现「时间飞了利息没动」。
    时钟被拨回（elapsed < 0）只重置计息基准，不倒扣利息。
    """
    if now is None:
        try:
            from ..runtime import require_clock
            now = require_clock().now()
        except Exception:
            return 0
    now = int(now)
    rows = db.query_all(
        "SELECT user_id, last_interest_ts FROM accounts WHERE debt > 1e-9")
    if not rows:
        return 0
    rate = config.BORROW_RATE_DAILY / 86400.0
    with LOCK, db.tx() as conn:
        for row in rows:
            uid = row["user_id"]
            last = int(row["last_interest_ts"] or 0)
            if last <= 0 or now < last:
                conn.execute("UPDATE accounts SET last_interest_ts = ? WHERE user_id = ?",
                             (now, uid))
                continue
            elapsed = now - last
            if elapsed <= 0:
                continue
            fresh = conn.execute("SELECT debt FROM accounts WHERE user_id = ?",
                                 (uid,)).fetchone()
            debt = float(fresh["debt"] or 0.0) if fresh else 0.0
            if debt <= 1e-9:
                conn.execute("UPDATE accounts SET last_interest_ts = 0 WHERE user_id = ?",
                             (uid,))
                continue
            interest = round(debt * rate * elapsed, 8)
            if interest <= 0:
                continue
            conn.execute(
                "UPDATE accounts SET debt = debt + ?, total_interest = total_interest + ?,"
                " last_interest_ts = ?, updated_at = ? WHERE user_id = ?",
                (interest, interest, now, db.now_str(), uid))
    return len(rows)


def check_liquidations(market: MarketEngine) -> list[dict]:
    """强平检查：有负债且「权益 / 持仓市值」低于维持保证金率的账户强制平仓。

    权益 = 可用现金 + 挂单冻结 + 持仓市值 - 负债。
    触发线：权益 < 持仓市值 × MAINTENANCE_MARGIN_RATIO（默认 0.5%）。
    3 倍满仓约在价格下跌 33% 时触发，10 倍约 9.5%，100 倍约 0.5%。
    """
    rows = db.query_all("SELECT user_id FROM accounts WHERE debt > 1e-9")
    results: list[dict] = []
    for row in rows:
        uid = row["user_id"]
        try:
            with LOCK, db.tx() as conn:
                fresh = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                                     (uid,)).fetchone()
                if not fresh or float(fresh["debt"] or 0.0) <= 1e-9:
                    continue
                pos_rows = conn.execute(
                    "SELECT p.*, s.last_price FROM positions p"
                    " LEFT JOIN symbols s ON s.symbol = p.symbol"
                    " WHERE p.user_id = ? AND p.qty > 0", (uid,)).fetchall()
                if not pos_rows:
                    continue
                mv = 0.0
                for p in pos_rows:
                    price = float(p["last_price"] or 0.0) \
                        or float(market.last_price(p["symbol"]) or 0.0) \
                        or float(p["avg_cost"] or 0.0)
                    mv += price * float(p["qty"])
                debt = float(fresh["debt"] or 0.0)
                equity = (float(fresh["cash"] or 0.0)
                          + float(fresh["frozen_cash"] or 0.0) + mv - debt)
                if mv <= 0 or equity >= mv * config.MAINTENANCE_MARGIN_RATIO - 1e-9:
                    continue
                results.append(_liquidate(conn, fresh, pos_rows, market, mv, equity))
        except Exception as exc:      # 单个账户强平失败不能拖垮行情线程
            print(f"[SimMarket] 强平检查异常 user={uid}: {exc}")
    return results


def _liquidate(conn, account, pos_rows, market: MarketEngine,
               mv: float, equity: float) -> dict:
    """强制平仓（在调用方的事务里执行）：撤单 → 市价卖出全部持仓 → 还款。"""
    uid = account["user_id"]
    ts = db.now_str()
    debt_before = float(account["debt"] or 0.0)

    # 1) 撤掉全部挂单，把冻结的现金 / 持仓释放出来
    conn.execute(
        "UPDATE orders SET status='cancelled', reject_reason=?, updated_at=?"
        " WHERE user_id=? AND status IN ('pending','partial')",
        ("保证金不足，强制平仓撤单", ts, uid))
    conn.execute(
        "UPDATE accounts SET cash = cash + frozen_cash, frozen_cash = 0 WHERE user_id = ?",
        (uid,))
    conn.execute("UPDATE positions SET frozen_qty = 0 WHERE user_id = ?", (uid,))

    # 2) 逐仓按最新价市价卖出（taker 费率），写委托 / 成交 / 已实现盈亏
    proceeds_total = 0.0
    fee_total = 0.0
    closed = 0
    for p in pos_rows:
        qty = float(p["qty"])
        if qty <= 0:
            continue
        price = float(p["last_price"] or 0.0) \
            or float(market.last_price(p["symbol"]) or 0.0) \
            or float(p["avg_cost"] or 0.0)
        if price <= 0:
            continue
        amount = price * qty
        fee = round(amount * config.TAKER_FEE, 8)
        proceeds = amount - fee
        cur = conn.execute(
            "INSERT INTO orders(user_id, symbol, side, type, price, qty, filled_qty,"
            " avg_fill_price, filled_amount, fee, status, reject_reason, created_at,"
            " updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'filled',?,?,?)",
            (uid, p["symbol"], "sell", "market", round(price, 8), _round_qty(qty),
             _round_qty(qty), round(price, 8), round(amount, 8), fee,
             "保证金不足，强制平仓", ts, ts))
        order_id = cur.lastrowid
        conn.execute(
            "INSERT INTO trades(order_id, user_id, symbol, side, price, qty, amount,"
            " fee, liquidity, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (order_id, uid, p["symbol"], "sell", round(price, 8), _round_qty(qty),
             round(amount, 8), fee, "taker", ts))
        realized = (price - float(p["avg_cost"])) * qty - fee
        conn.execute(
            "UPDATE positions SET qty=0, frozen_qty=0, realized_pnl=realized_pnl+?,"
            " updated_at=? WHERE id=?", (round(realized, 8), ts, p["id"]))
        conn.execute(
            "UPDATE accounts SET realized_pnl = realized_pnl + ? WHERE user_id = ?",
            (round(realized, 8), uid))
        proceeds_total += proceeds
        fee_total += fee
        closed += 1

    # 3) 回款入账并还款；资不抵债的剩余负债保留在账上（真实交易所的穿仓处理）
    acc = conn.execute("SELECT * FROM accounts WHERE user_id = ?", (uid,)).fetchone()
    cash = float(acc["cash"] or 0.0) + proceeds_total
    debt = debt_before
    repay = min(cash, debt)
    cash -= repay
    debt = max(0.0, debt - repay)
    conn.execute(
        "UPDATE accounts SET cash = ?, debt = ?, total_fee = total_fee + ?,"
        " last_interest_ts = ?, updated_at = ? WHERE user_id = ?",
        (round(cash, 8), round(debt, 8), round(fee_total, 8),
         0 if debt <= 1e-9 else acc["last_interest_ts"], ts, uid))
    _flow(conn, uid, "liquidation", round(proceeds_total, 8), round(cash, 8), None,
          f"强制平仓 {closed} 个持仓，还款 {repay:.2f} USDT")
    conn.execute(
        "INSERT INTO audit_logs(actor_id, actor_name, action, detail, created_at)"
        " VALUES(NULL, ?, ?, ?, ?)",
        ("system", "强制平仓",
         f"user={uid} 权益={equity:.2f} 市值={mv:.2f} 负债={debt_before:.2f} "
         f"平仓回款={proceeds_total:.2f} 剩余负债={debt:.2f}", ts))
    return {
        "user_id": uid,
        "closed": closed,
        "proceeds": round(proceeds_total, 2),
        "repaid": round(repay, 2),
        "debt_left": round(debt, 2),
    }


# ---------------------------------------------------------------- 结算
"""结算在币圈是什么

股票模拟盘有「收盘」，所以结算 = 换日：恢复 T+1、重置基准、写快照。
币圈 7×24 没有收盘，但**账务仍然需要周期**，否则资产曲线没有刻度，
「这周赚了多少」只能靠人肉记账。所以这里的结算做三件事：

    1. 重置行情周期基准 —— 让 24h 涨跌幅从结算点重新起算
    2. 给每个账户写一条资产快照 —— 资产曲线的最小刻度
    3. 记下「上次结算周期」—— 下一次靠它判断该不该再结算

触发方式有三种，见 auto_settle / debug_service.settle_now。
"""

_SETTLE_LOCK = threading.RLock()


def settle_period_hours() -> float:
    """结算周期长度（虚拟小时）。默认 24，可选 1 / 4 / 8 / 24。"""
    hours = db.get_float("settle_period_hours", float(config.DEFAULT_SETTLE_PERIOD_HOURS))
    return hours if hours > 0 else float(config.DEFAULT_SETTLE_PERIOD_HOURS)


def settle_mode() -> str:
    """auto = 跨周期自动结算；manual = 只能手动点。"""
    mode = (db.get_setting("settle_mode", config.DEFAULT_SETTLE_MODE) or "").strip().lower()
    return mode if mode in ("auto", "manual") else config.DEFAULT_SETTLE_MODE


def period_key(ts: int | None = None) -> str:
    """把时刻截断到结算周期，得到「周期键」，例如 2026-12-14 00:00。"""
    if ts is None:
        from ..runtime import require_clock
        ts = require_clock().now()
    hours = settle_period_hours()
    moment = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    if hours >= 24:
        return moment.strftime("%Y-%m-%d 00:00")
    block = int(moment.hour // hours)
    start = moment.replace(hour=int(block * hours), minute=0, second=0, microsecond=0)
    return start.strftime("%Y-%m-%d %H:%M")


def settle(force: bool = False) -> dict:
    """结算一次。force=False 时，同一周期只结算一次（重复调用是空操作）。

    返回 {settled, period, day, accounts, at}。
    """
    from ..runtime import require_clock, require_market

    with _SETTLE_LOCK:
        clock = require_clock()
        key = period_key(clock.now())
        day = clock.today_str()
        last = db.get_setting("last_settle_period", "")
        if not force and last == key:
            return {"settled": False, "period": key, "day": day,
                    "accounts": 0, "at": db.get_setting("last_settle_at", "")}

        # 结算前先把负债利息计到当前时刻，快照里的总资产才是扣过利息的
        try:
            accrue_interest(clock.now())
        except Exception:
            pass

        # 1) 行情周期基准：只有跨过「日界」才重置，让 24h 涨跌幅从新的一天起算。
        #    结算周期可能是 1 小时，但「24h 高低」不该每小时清零一次，
        #    所以基准重置跟日期走，快照跟结算周期走，两者解耦。
        #    首次结算不动它，保留种子行情的高低开收，否则一启动全是 0。
        if last and day != db.get_setting("last_settle_day", ""):
            try:
                require_market().reset_period_baseline()
            except Exception:
                pass

        # 2) 逐账户写快照
        ts = db.now_str()
        accounts = 0
        with db.LOCK:
            with db.tx() as conn:
                for acc in conn.execute("SELECT * FROM accounts").fetchall():
                    uid = acc["user_id"]
                    row = conn.execute(
                        "SELECT COALESCE(SUM(p.qty * s.last_price), 0) FROM positions p"
                        " JOIN symbols s ON s.symbol = p.symbol"
                        " WHERE p.user_id = ? AND p.qty > 0", (uid,)).fetchone()
                    market_value = round(float(row[0] or 0), 2)
                    debt = round(float(acc["debt"] or 0.0), 2)
                    total = round(round(float(acc["cash"]), 2)
                                  + round(float(acc["frozen_cash"]), 2)
                                  + market_value - debt, 2)
                    prev = conn.execute(
                        "SELECT total_asset FROM asset_snapshots WHERE user_id = ?"
                        " AND period < ? ORDER BY period DESC LIMIT 1",
                        (uid, key)).fetchone()
                    base = (float(prev["total_asset"]) if prev
                            else float(acc["initial_capital"] or total))
                    conn.execute(
                        "INSERT INTO asset_snapshots(user_id, period, day, total_asset,"
                        " cash, frozen_cash, market_value, debt, pnl, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(user_id, period) DO UPDATE SET"
                        " total_asset=excluded.total_asset, cash=excluded.cash,"
                        " frozen_cash=excluded.frozen_cash,"
                        " market_value=excluded.market_value, debt=excluded.debt,"
                        " pnl=excluded.pnl, created_at=excluded.created_at",
                        (uid, key, day, total, round(float(acc["cash"]), 2),
                         round(float(acc["frozen_cash"]), 2), market_value, debt,
                         round(total - base, 2), ts))
                    accounts += 1

        # 3) 记账：下次靠它判断该不该再结算
        db.set_setting("last_settle_period", key)
        db.set_setting("last_settle_day", day)
        db.set_setting("last_settle_at", ts)
        return {"settled": True, "period": key, "day": day,
                "accounts": accounts, "at": ts}


def auto_settle() -> dict:
    """行情 tick / 时间瞬移之后调用：该结算就结算。

    这是「定时」与「事件驱动」两种触发方式的共同入口：
    定时靠 tick 周期性调用，事件驱动靠步进/跳转/快进后立即调用。
    模式为 manual 时直接跳过，把节奏交给人。
    """
    if settle_mode() != "auto":
        return {"settled": False, "period": period_key(), "mode": "manual",
                "day": "", "accounts": 0, "at": ""}
    return settle()

