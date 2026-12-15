"""交易服务（优化版 trading_service_optimized.py，原 trading_service.py 不改）。

对外函数、参数、返回值和错误码与 trading_service.py 一致。
这一版把两件容易出错的事改明确：下单读盘口改到事务外面，
避免握着数据库锁再去拿行情锁；结算前计息或重置基准失败时把原因打出来，
不再吞掉异常。结算本身仍然继续，返回值不变。

交易服务：下单、撮合、撤单、账户与持仓。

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

import math
import threading
import time
import zlib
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
    """稳定伪随机：同一张单在同一档的成交比例固定，便于复现。

    用 zlib.crc32 而不是内置 hash()：内置 hash() 每次启动都会加随机盐，
    重启后同一张单的成交比例就变了，撮合结果无法复现。
    """
    h = zlib.crc32(key.encode("utf-8")) % 1000
    return TAKE_MIN + (TAKE_MAX - TAKE_MIN) * (h / 1000.0)


def _is_opening(side: str, direction: str) -> bool:
    """是否为开仓/加仓单（做多买入、做空卖出）；平仓单不新增保证金占用。"""
    direction = direction or "long"
    return (direction == "long" and side == "buy") or \
           (direction == "short" and side == "sell")


def _mark_price(row, market: MarketEngine) -> float:
    """持仓估值价：行情表最新价 → 内存最新价 → 持仓均价，依次兜底。"""
    price = float(row["last_price"] or 0.0)
    if price <= 0:
        price = float(market.last_price(row["symbol"]) or 0.0)
    return price or float(row["avg_cost"] or 0.0)


def _margin_error(verb: str, leverage: float, own_margin: float,
                  notional: float, available_margin: float) -> ApiError:
    """开仓保证金不足时的统一错误（verb：'' 做多 / '做空'）。"""
    return ApiError(
        f"可用保证金不足：{leverage:g} 倍杠杆下本单{verb}需要保证金 "
        f"{own_margin:,.2f} USDT（名义 {notional:,.2f} / {leverage:g} + 手续费），"
        f"可用 {available_margin:,.2f}；当前最多可开约 "
        f"{available_margin * leverage:,.2f} USDT 名义仓位",
        400, "insufficient_cash")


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

    # 持仓 qty 带符号：正数 = 多头，负数 = 空头
    positions = db.query_all(
        "SELECT p.*, s.name, s.last_price FROM positions p"
        " LEFT JOIN symbols s ON s.symbol = p.symbol"
        " WHERE p.user_id = ? AND p.qty != 0"
        " ORDER BY ABS(p.qty) * COALESCE(s.last_price, p.avg_cost) DESC",
        (user_id,))

    long_value = 0.0
    short_value = 0.0
    pos_out = []
    for row in positions:
        qty = float(row["qty"])
        last = row["last_price"] or row["avg_cost"]
        value = round(last * qty, 2)          # 空头为负数
        if qty > 0:
            long_value += value
        else:
            short_value += -value
        abs_qty = abs(qty)
        cost = row["avg_cost"] * abs_qty
        if qty > 0:
            pnl = round(value - cost, 2)
        else:
            pnl = round((row["avg_cost"] - last) * abs_qty, 2)
        pos_out.append({
            "symbol": row["symbol"],
            "name": row["name"] or row["symbol"],
            "direction": "long" if qty > 0 else "short",
            "qty": _round_qty(qty),                 # 带符号：空头为负
            "abs_qty": _round_qty(abs_qty),
            "available_qty": _round_qty(max(0.0, abs_qty - row["frozen_qty"])),
            "frozen_qty": _round_qty(row["frozen_qty"]),
            "avg_cost": round(row["avg_cost"], 8),
            "last": round(last, 8),
            "market_value": value,                  # 带符号：空头为负
            "pnl": pnl,
            "pnl_pct": round(pnl / cost * 100, 2) if cost else 0.0,
        })

    # 用「按分取整后的分项」相加，保证界面上 总资产 = 可用 + 冻结 + 市值(净) - 负债 严格成立
    # （直接对未取整的合计 round 会出现 5000669.07 vs 5000669.06 这种 1 分钱差）
    cash_r = round(account["cash"], 2)
    frozen_r = round(account["frozen_cash"], 2)
    long_value = round(long_value, 2)
    short_value = round(short_value, 2)
    market_value = round(long_value - short_value, 2)      # 净市值（空头为负）
    gross_value = round(long_value + short_value, 2)       # 总敞口（多空绝对值之和）
    debt_r = round(max(0.0, float(account.get("debt") or 0.0)), 2)
    leverage = max(1.0, float(account.get("leverage") or config.DEFAULT_LEVERAGE))
    total = round(cash_r + frozen_r + market_value - debt_r, 2)
    initial = account["initial_capital"] or 1.0
    # 保证金率 = 权益 / 总敞口；没有持仓时无意义，返回 None
    margin_ratio = round(total / gross_value * 100, 2) if gross_value > 0 else None
    # 可用保证金 = 权益 - (总敞口 + 未成交开仓单名义) / 杠杆
    pending = _pending_open_notional_db(user_id)
    available_margin = max(0.0, total - (gross_value + pending) / leverage)
    return {
        "cash": cash_r,
        "frozen_cash": frozen_r,
        "market_value": market_value,
        "long_value": long_value,
        "short_value": short_value,
        "gross_value": gross_value,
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
        "available_margin": round(available_margin, 2),
        # 当前可用保证金按杠杆还能开出的名义仓位（不含手续费，仅作界面提示）
        "buying_power": round(available_margin * leverage, 2),
        "max_leverage": config.effective_max_leverage(),
        "max_order_notional": config.MAX_ORDER_NOTIONAL,
        "borrow_rate_daily": config.BORROW_RATE_DAILY,
        "maintenance_ratio": config.MAINTENANCE_MARGIN_RATIO,
    }


def _pending_open_notional_db(user_id: int) -> float:
    """未成交的「开仓/加仓」委托占用的名义金额（用于计算可用保证金）。"""
    rows = db.query_all(
        "SELECT side, direction, price, qty, filled_qty FROM orders"
        " WHERE user_id = ? AND status IN ('pending','partial')", (user_id,))
    return _pending_notional(rows)


def _pending_notional(rows) -> float:
    """把一组未成交委托里「开仓方向」的剩余名义金额加总。"""
    total = 0.0
    for o in rows:
        if not _is_opening(o["side"], o["direction"]):
            continue
        remaining = max(0.0, float(o["qty"] or 0.0) - float(o["filled_qty"] or 0.0))
        total += remaining * float(o["price"] or 0.0)
    return total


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
        if value < float(account["leverage"] or 1.0):
            # 降杠杆：当前持仓（多空都算）按新杠杆需要的保证金不能超过权益
            row = conn.execute(
                "SELECT COALESCE(SUM(ABS(p.qty) * s.last_price), 0) gross,"
                " COALESCE(SUM(p.qty * s.last_price), 0) net FROM positions p"
                " JOIN symbols s ON s.symbol = p.symbol"
                " WHERE p.user_id = ? AND p.qty != 0", (user_id,)).fetchone()
            gross = float(row["gross"] or 0.0)
            net = float(row["net"] or 0.0)
            equity = (float(account["cash"] or 0.0)
                      + float(account["frozen_cash"] or 0.0) + net - debt)
            if gross > 0 and equity < gross / value - 1e-6:
                raise ApiError(
                    f"当前持仓按 {value:g} 倍杠杆需要保证金 {gross / value:,.2f} USDT，"
                    f"账户权益只有 {equity:,.2f}，请先减仓或还款再降杠杆",
                    400, "leverage_too_low")
        conn.execute("UPDATE accounts SET leverage = ?, updated_at = ? WHERE user_id = ?",
                     (value, db.now_str(), user_id))
    return {"ok": True, "leverage": value, "account": get_account(user_id)}


# ---------------------------------------------------------------- 下单
def _account_metrics(conn, user_id: int, market: MarketEngine) -> dict:
    """事务内计算账户保证金指标（多空双向，含未成交开仓单占用）。

    权益 = 可用现金 + 挂单冻结 + 净持仓市值（多头为正、空头为负） - 负债
    总敞口 = Σ|持仓数量| × 最新价
    可用保证金 = 权益 - (总敞口 + 未成交开仓单名义) / 杠杆
    """
    acc = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                       (user_id,)).fetchone()
    if not acc:
        return {}
    rows = conn.execute(
        "SELECT p.symbol, p.qty, p.avg_cost, s.last_price FROM positions p"
        " LEFT JOIN symbols s ON s.symbol = p.symbol"
        " WHERE p.user_id = ? AND p.qty != 0", (user_id,)).fetchall()
    long_value = 0.0
    short_value = 0.0
    for r in rows:
        qty = float(r["qty"] or 0.0)
        price = _mark_price(r, market)
        value = price * abs(qty)
        if qty > 0:
            long_value += value
        else:
            short_value += value
    pending = _pending_notional(conn.execute(
        "SELECT side, direction, price, qty, filled_qty FROM orders"
        " WHERE user_id = ? AND status IN ('pending','partial')",
        (user_id,)).fetchall())
    leverage = max(1.0, float(acc["leverage"] or config.DEFAULT_LEVERAGE))
    cash = float(acc["cash"] or 0.0)
    frozen = float(acc["frozen_cash"] or 0.0)
    debt = float(acc["debt"] or 0.0)
    net_mv = long_value - short_value
    equity = cash + frozen + net_mv - debt
    gross = long_value + short_value
    available = max(0.0, equity - (gross + pending) / leverage)
    return {
        "account": acc, "leverage": leverage,
        "cash": cash, "frozen_cash": frozen, "debt": debt,
        "long_value": long_value, "short_value": short_value,
        "gross_value": gross, "net_market_value": net_mv,
        "equity": equity, "pending_notional": pending,
        "available_margin": available,
    }


def place_order(user_id: int, payload: dict, market: MarketEngine) -> dict:
    symbol = str(payload.get("symbol") or "").strip()
    side = str(payload.get("side") or "").strip().lower()
    order_type = str(payload.get("type") or "limit").strip().lower()
    raw_dir = str(payload.get("direction") or "").strip().lower()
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
    if raw_dir not in ("", "long", "short"):
        raise ApiError("交易方向只能是 long（做多）或 short（做空）", 400, "bad_direction")
    if order_type not in ("limit", "market"):
        raise ApiError("委托类型只能是 limit 或 market", 400, "bad_type")
    if qty <= 0 or not math.isfinite(qty):
        raise ApiError("数量必须大于 0", 400, "bad_qty")
    if order_type == "limit" and (price <= 0 or not math.isfinite(price)):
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

    # 盘口在事务外拍下来。事务里再读行情会握着数据库锁去拿行情锁，
    # 和「行情锁里写库」的路径相反，两边会互相等待。
    # 单线程下这一拍和原来在事务里读到的是同一本盘口。
    book = market.book(symbol)

    with LOCK, db.tx() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                               (user_id,)).fetchone()
        if not account:
            raise ApiError("账户不存在", 404, "no_account")
        pos = conn.execute(
            "SELECT * FROM positions WHERE user_id = ? AND symbol = ?",
            (user_id, symbol)).fetchone()
        pos_qty = float(pos["qty"]) if pos else 0.0

        # 不传 direction 时按现有持仓推断（兼容旧接口：老用户默认做多）
        direction = raw_dir
        if not direction:
            if pos_qty < -1e-12:
                direction = "short"
            else:
                direction = "long"

        metrics = _account_metrics(conn, user_id, market)
        leverage = metrics["leverage"]
        available_margin = metrics["available_margin"]
        fee_est = notional * config.TAKER_FEE

        # ---------- 冻结 / 保证金校验 ----------
        frozen_amount = 0.0
        if side == "buy" and direction == "long":
            # 开多 / 加多：冻结全额（自有现金不足时差额自动借入）
            if pos_qty < -1e-12:
                raise ApiError("当前持有空头仓位，请先平空再做多", 400, "position_conflict")
            need = round(notional + fee_est, 8)
            own_margin = notional / leverage + fee_est
            if available_margin + 1e-9 < own_margin:
                raise _margin_error("", leverage, own_margin, notional, available_margin)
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
        elif side == "sell" and direction == "long":
            # 平多 / 减多：冻结要卖出的币
            if pos_qty <= 1e-12:
                raise ApiError("没有可卖出的多头持仓（要做空请选择做空方向）",
                               400, "insufficient_position")
            available = pos_qty - float(pos["frozen_qty"] or 0.0)
            if available + 1e-9 < qty:
                raise ApiError(
                    f"可用持仓不足：需要 {qty:g}，可用 {max(0.0, available):g}",
                    400, "insufficient_position")
            conn.execute(
                "UPDATE positions SET frozen_qty = frozen_qty + ?, updated_at = ?"
                " WHERE id = ?", (qty, db.now_str(), pos["id"]))
        elif side == "sell" and direction == "short":
            # 开空 / 加空：不冻结现金，保证金占用由未成交开仓单名义计入可用保证金
            if pos_qty > 1e-12:
                raise ApiError("当前持有多头仓位，请先平多再做空", 400, "position_conflict")
            own_margin = notional / leverage + fee_est
            if available_margin + 1e-9 < own_margin:
                raise _margin_error("做空", leverage, own_margin, notional, available_margin)
        else:
            # 平空 / 减空（buy + short）：冻结要支付的现金 + 要平掉的空头持仓
            # 持仓必须像平多那样冻结：否则同一空头可以挂出多张平仓单，
            # 其中一张成交后，其余挂单就成了「无仓可平」的孤儿单
            if pos_qty >= -1e-12:
                raise ApiError("没有可平仓的空头持仓", 400, "insufficient_position")
            available = abs(pos_qty) - float(pos["frozen_qty"] or 0.0)
            if available + 1e-9 < qty:
                raise ApiError(
                    f"可平空数量不足：需要 {qty:g}，可平 {max(0.0, available):g}",
                    400, "insufficient_position")
            need = round(notional + fee_est, 8)
            if float(account["cash"]) + 1e-9 < need:
                raise ApiError(
                    f"可用资金不足：平空需要 {need:,.2f} USDT，"
                    f"可用 {float(account['cash']):,.2f}", 400, "insufficient_cash")
            frozen_amount = need
            conn.execute(
                "UPDATE accounts SET cash = cash - ?, frozen_cash = frozen_cash + ?,"
                " updated_at = ? WHERE user_id = ?",
                (frozen_amount, frozen_amount, db.now_str(), user_id))
            conn.execute(
                "UPDATE positions SET frozen_qty = frozen_qty + ?, updated_at = ?"
                " WHERE id = ?", (qty, db.now_str(), pos["id"]))

        cur = conn.execute(
            "INSERT INTO orders(user_id, symbol, side, direction, type, price, qty,"
            " filled_qty, avg_fill_price, filled_amount, fee, status, reject_reason,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,0,0,0,0,'pending','',?,?)",
            (user_id, symbol, side, direction, order_type, round(ref_price, 8), qty,
             db.now_str(), db.now_str()))
        order_id = cur.lastrowid

        # ---------- 立即撮合（taker） ----------
        limit = price if order_type == "limit" else 0.0
        fills, remaining = _match(side, qty, book, limit, "taker", f"{order_id}")

        for fill in fills:
            _settle_fill(conn, user_id, order_id, symbol, side, direction, fill,
                         frozen_amount / qty if qty else 0.0)

        filled_qty = sum(f["qty"] for f in fills)
        if filled_qty > 0:
            _update_order_progress(conn, order_id)

        # ---------- 收尾 ----------
        if order_type == "market":
            if filled_qty <= 0:
                _release_all(conn, user_id, order_id, symbol, side, direction,
                             qty, frozen_amount)
                conn.execute(
                    "UPDATE orders SET status='cancelled', reject_reason=?, updated_at=?"
                    " WHERE id=?", ("盘口深度不足，未能成交", db.now_str(), order_id))
            elif remaining > 1e-9:
                _release_all(conn, user_id, order_id, symbol, side, direction,
                             remaining, frozen_amount * remaining / qty)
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
                 direction: str, fill: dict, frozen_per_unit: float) -> None:
    """结算一笔成交：改资金、改持仓、记流水、记成交。

    direction + side 四种组合：
        long  + buy  → 开多/加多（可能借入 USDT）
        long  + sell → 平多/减多
        short + sell → 开空/加空（收到卖出回款，持仓记为负数）
        short + buy  → 平空/减空（用现金买回，结算空头盈亏）
    """
    price = float(fill["price"])
    qty = float(fill["qty"])
    amount = price * qty
    fee = _fee(amount, fill.get("liquidity", "taker"))

    account = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                           (user_id,)).fetchone()
    pos = conn.execute("SELECT * FROM positions WHERE user_id=? AND symbol=?",
                       (user_id, symbol)).fetchone()

    # 平仓单先校验持仓、再动账：校验不通过直接抛错回滚，
    # 不能留下「钱已经改了、仓还没改」的半截状态
    if side == "buy" and direction == "short":
        if not pos or float(pos["qty"] or 0.0) >= -1e-12:
            raise ApiError("空头持仓记录丢失，无法平空", 500, "position_lost")
        held = abs(float(pos["qty"]))
        if qty > held + 1e-8:
            raise ApiError(f"可平空数量不足：需要 {qty:g}，可平 {held:g}",
                           400, "insufficient_position")
    elif side == "sell" and direction == "long":
        if not pos or float(pos["qty"] or 0.0) <= 1e-12:
            raise ApiError("多头持仓记录丢失，无法卖出", 500, "position_lost")
        held = float(pos["qty"])
        if qty > held + 1e-8:
            raise ApiError(f"可用持仓不足：需要 {qty:g}，可用 {held:g}",
                           400, "insufficient_position")

    if side == "buy":
        # 买单（开多 / 平空）：下单时钱已经从「可用」挪到「冻结」，成交从冻结里扣。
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

        if direction == "long":
            _flow(conn, user_id, "buy", -pay, cash, order_id,
                  f"买入开多 {symbol} {qty:g} @ {price:g}")
            if pos and float(pos["qty"] or 0.0) > 0:
                new_qty = pos["qty"] + qty
                new_cost = (pos["avg_cost"] * pos["qty"] + amount + fee) / new_qty
                conn.execute(
                    "UPDATE positions SET qty=?, avg_cost=?, updated_at=? WHERE id=?",
                    (_round_qty(new_qty), round(new_cost, 8), db.now_str(), pos["id"]))
            elif pos:
                conn.execute(
                    "UPDATE positions SET qty=?, frozen_qty=0, avg_cost=?, opened_at=?,"
                    " updated_at=? WHERE id=?",
                    (_round_qty(qty), round((amount + fee) / qty, 8), db.now_str(),
                     db.now_str(), pos["id"]))
            else:
                conn.execute(
                    "INSERT INTO positions(user_id, symbol, qty, frozen_qty, avg_cost,"
                    " realized_pnl, opened_at, updated_at) VALUES(?,?,?,0,?,0,?,?)",
                    (user_id, symbol, _round_qty(qty), round((amount + fee) / qty, 8),
                     db.now_str(), db.now_str()))
        else:
            # 平空 / 减空：用现金买回，结算空头已实现盈亏（同时释放冻结的空头持仓）
            _flow(conn, user_id, "buy", -pay, cash, order_id,
                  f"买入平空 {symbol} {qty:g} @ {price:g}")
            realized = (float(pos["avg_cost"]) - price) * qty - fee
            new_qty = float(pos["qty"]) + qty
            if abs(new_qty) <= 1e-8:
                new_qty = 0.0
            conn.execute(
                "UPDATE positions SET qty=?, frozen_qty=MAX(0, frozen_qty - ?),"
                " realized_pnl=realized_pnl+?, updated_at=? WHERE id=?",
                (_round_qty(new_qty), qty, round(realized, 8), db.now_str(), pos["id"]))
            conn.execute(
                "UPDATE accounts SET realized_pnl = realized_pnl + ? WHERE user_id = ?",
                (round(realized, 8), user_id))
    else:
        # 卖单（平多 / 开空）
        if direction == "long":
            cash = account["cash"] + amount - fee
            conn.execute(
                "UPDATE accounts SET cash=?, total_fee=total_fee+?,"
                " updated_at=? WHERE user_id=?",
                (round(cash, 8), fee, db.now_str(), user_id))
            _flow(conn, user_id, "sell", amount - fee, cash, order_id,
                  f"卖出平多 {symbol} {qty:g} @ {price:g}")
            realized = (price - float(pos["avg_cost"])) * qty - fee
            new_qty = max(0.0, float(pos["qty"]) - qty)
            conn.execute(
                "UPDATE positions SET qty=?, frozen_qty=MAX(0, frozen_qty - ?),"
                " realized_pnl=realized_pnl+?, updated_at=? WHERE id=?",
                (_round_qty(new_qty), qty, round(realized, 8), db.now_str(), pos["id"]))
            conn.execute(
                "UPDATE accounts SET realized_pnl = realized_pnl + ? WHERE user_id = ?",
                (round(realized, 8), user_id))
        else:
            # 开空 / 加空：卖出借来的币，回款入账，持仓记为负数
            cash = account["cash"] + amount - fee
            conn.execute(
                "UPDATE accounts SET cash=?, total_fee=total_fee+?,"
                " updated_at=? WHERE user_id=?",
                (round(cash, 8), fee, db.now_str(), user_id))
            _flow(conn, user_id, "sell", amount - fee, cash, order_id,
                  f"卖出开空 {symbol} {qty:g} @ {price:g}")
            if pos and float(pos["qty"] or 0.0) < -1e-12:
                old_abs = abs(float(pos["qty"]))
                new_abs = old_abs + qty
                new_cost = (float(pos["avg_cost"]) * old_abs + price * qty) / new_abs
                conn.execute(
                    "UPDATE positions SET qty=?, avg_cost=?, updated_at=? WHERE id=?",
                    (_round_qty(-new_abs), round(new_cost, 8), db.now_str(), pos["id"]))
            elif pos:
                conn.execute(
                    "UPDATE positions SET qty=?, frozen_qty=0, avg_cost=?, opened_at=?,"
                    " updated_at=? WHERE id=?",
                    (_round_qty(-qty), round(price, 8), db.now_str(), db.now_str(),
                     pos["id"]))
            else:
                conn.execute(
                    "INSERT INTO positions(user_id, symbol, qty, frozen_qty, avg_cost,"
                    " realized_pnl, opened_at, updated_at) VALUES(?,?,?,0,?,0,?,?)",
                    (user_id, symbol, _round_qty(-qty), round(price, 8),
                     db.now_str(), db.now_str()))

    conn.execute(
        "INSERT INTO trades(order_id, user_id, symbol, side, price, qty, amount, fee,"
        " liquidity, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (order_id, user_id, symbol, side, price, _round_qty(qty),
         round(amount, 8), fee, fill.get("liquidity", "taker"), db.now_str()))

    # 成交找零 / 卖出回款后，有负债就先还债（不改变权益，只减少利息）
    _repay_debt(conn, user_id)


def _release_all(conn, user_id: int, order_id: int, symbol: str, side: str,
                 direction: str, qty: float, frozen_amount: float) -> None:
    """订单结束时释放剩余冻结（买单冻现金，平空单还冻空头持仓，平多单冻多头持仓）。"""
    if side == "buy":
        if frozen_amount > 0:
            conn.execute(
                "UPDATE accounts SET cash = cash + ?,"
                " frozen_cash = MAX(0, frozen_cash - ?), updated_at = ? WHERE user_id = ?",
                (round(frozen_amount, 8), round(frozen_amount, 8),
                 db.now_str(), user_id))
            # 买单撤销 / 未成交部分释放出来的钱，先拿去还杠杆借款
            _repay_debt(conn, user_id)
        if direction == "short" and qty > 0:
            # 平空挂单冻结的是空头持仓：撤单 / 未成交部分同样要释放
            conn.execute(
                "UPDATE positions SET frozen_qty = MAX(0, frozen_qty - ?),"
                " updated_at = ? WHERE user_id = ? AND symbol = ?",
                (_round_qty(qty), db.now_str(), user_id, symbol))
    elif direction == "long":
        # 只有多头卖出挂单才冻结币量；开空挂单不冻结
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
        try:
            _tick_limit_order(order["id"], market.book(order["symbol"]))
        except ApiError as exc:
            # 成交时才发现仓位已不存在 / 不足（典型：同一空头挂了多张平仓单，
            # 其中一张成交后，其余挂单成了「无仓可平」的孤儿单）。
            # 这种单永远成交不了；若不处理，每个 tick 都会抛错回滚，
            # 行情线程会陷入无限报错，还会连累后面的强平与结算检查。
            # 这里在事务回滚之后单独撤销它并释放冻结，让它体面退场。
            print(f"[SimMarket] 挂单 #{order['id']} 无法成交，自动撤销：{exc.message}")
            try:
                _abort_stale_order(order["id"], exc.message)
            except Exception as abort_exc:
                print(f"[SimMarket] 自动撤销挂单 #{order['id']} 失败：{abort_exc}")


def _tick_limit_order(order_id: int, book: dict) -> None:
    with LOCK, db.tx() as conn:
        fresh = conn.execute("SELECT * FROM orders WHERE id = ?",
                             (order_id,)).fetchone()
        if not fresh or fresh["status"] not in ("pending", "partial"):
            return
        # 剩余数量必须用事务里刚读到的 fresh 行算，不能用户外循环的旧值：
        # 两次读取之间这张单可能已经被别的线程部分成交了。
        remaining = fresh["qty"] - fresh["filled_qty"]
        if remaining <= 1e-9:
            return
        direction = fresh["direction"] or "long"
        # 平仓单先确认对应持仓还在：旧版本平空挂单不冻结持仓，同一空头可能挂出
        # 多张平仓单，其中一张成交后其余的就成了「无仓可平」的孤儿单。
        # 这种单直接撤销并释放冻结，不必等价格撞上来才报错。
        if not _is_opening(fresh["side"], direction):
            pos = conn.execute(
                "SELECT qty FROM positions WHERE user_id = ? AND symbol = ?",
                (fresh["user_id"], fresh["symbol"])).fetchone()
            pos_qty = float(pos["qty"] or 0.0) if pos else 0.0
            has_pos = pos_qty < -1e-12 if fresh["side"] == "buy" else pos_qty > 1e-12
            if not has_pos:
                _cancel_remaining(conn, fresh, direction, remaining,
                                  "持仓已不存在，平仓委托自动撤销")
                return

        fills, left = _match(fresh["side"], remaining, book, fresh["price"],
                             "maker", f"t{fresh['id']}")
        if not fills:
            return

        # 挂单成交时按自己的挂单价冻结额度释放（买入）
        frozen_per_unit = 0.0
        if fresh["side"] == "buy":
            frozen_per_unit = fresh["price"] * (1 + config.TAKER_FEE)

        for fill in fills:
            _settle_fill(conn, fresh["user_id"], fresh["id"], fresh["symbol"],
                         fresh["side"], direction, fill, frozen_per_unit)
        _update_order_progress(conn, fresh["id"])

        updated = conn.execute("SELECT * FROM orders WHERE id = ?",
                               (fresh["id"],)).fetchone()
        if updated["filled_qty"] >= updated["qty"] - 1e-9:
            conn.execute(
                "UPDATE orders SET status='filled', updated_at=? WHERE id=?",
                (db.now_str(), fresh["id"]))
            if fresh["side"] == "buy":
                leftover = fresh["price"] * (1 + config.TAKER_FEE) * left
                _release_all(conn, fresh["user_id"], fresh["id"], fresh["symbol"],
                             "buy", direction, left, leftover)
        else:
            conn.execute(
                "UPDATE orders SET status='partial', updated_at=? WHERE id=?",
                (db.now_str(), fresh["id"]))


def _cancel_remaining(conn, fresh, direction: str, remaining: float,
                      reason: str) -> None:
    """作废挂单的剩余数量：释放冻结（现金 / 持仓），已成交部分保留。

    状态口径与撤单一致：一笔都没成交记 cancelled，已有部分成交记 partial。
    """
    if remaining <= 1e-9:
        return
    frozen = 0.0
    if fresh["side"] == "buy":
        frozen = fresh["price"] * (1 + config.TAKER_FEE) * remaining
    _release_all(conn, fresh["user_id"], fresh["id"], fresh["symbol"],
                 fresh["side"], direction, remaining, frozen)
    status = "partial" if float(fresh["filled_qty"] or 0.0) > 1e-9 else "cancelled"
    conn.execute(
        "UPDATE orders SET status=?, reject_reason=?, updated_at=? WHERE id=?",
        (status, reason, db.now_str(), fresh["id"]))


def _abort_stale_order(order_id: int, reason: str) -> None:
    """撤销一张永远成交不了的挂单（独立事务：调用方的事务已因异常回滚）。"""
    with LOCK, db.tx() as conn:
        fresh = conn.execute("SELECT * FROM orders WHERE id = ?",
                             (order_id,)).fetchone()
        if not fresh or fresh["status"] not in ("pending", "partial"):
            return
        remaining = float(fresh["qty"] or 0.0) - float(fresh["filled_qty"] or 0.0)
        _cancel_remaining(conn, fresh, fresh["direction"] or "long",
                          remaining, reason)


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
        direction = row["direction"] or "long"
        if row["side"] == "buy":
            frozen = row["price"] * (1 + config.TAKER_FEE) * remaining
            _release_all(conn, user_id, order_id, row["symbol"], "buy",
                         direction, remaining, frozen)
        else:
            _release_all(conn, user_id, order_id, row["symbol"], "sell",
                         direction, remaining, 0.0)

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
        "direction": (row["direction"] if "direction" in row.keys() else "long") or "long",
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
        "SELECT t.*, COALESCE(o.direction, 'long') AS direction FROM trades t"
        " LEFT JOIN orders o ON o.id = t.order_id"
        " WHERE t.user_id = ? ORDER BY t.id DESC LIMIT ?",
        (user_id, max(1, int(limit))))
    return [{
        "id": r["id"],
        "order_id": r["order_id"],
        "symbol": r["symbol"],
        "side": r["side"],
        "direction": r["direction"] or "long",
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
    """强平检查：有持仓且「权益 / 总敞口」低于维持保证金率的账户强制平仓。

    权益 = 可用现金 + 挂单冻结 + 净持仓市值（多头为正、空头为负） - 负债
    总敞口 = Σ|持仓数量| × 最新价
    触发线：权益 < 总敞口 × MAINTENANCE_MARGIN_RATIO（默认 0.5%）。
    多空都适用：空头持仓不产生 debt，所以按持仓账户查而不是按负债查。
    """
    rows = db.query_all("SELECT DISTINCT user_id FROM positions WHERE qty != 0")
    results: list[dict] = []
    for row in rows:
        uid = row["user_id"]
        try:
            with LOCK, db.tx() as conn:
                fresh = conn.execute("SELECT * FROM accounts WHERE user_id = ?",
                                     (uid,)).fetchone()
                if not fresh:
                    continue
                pos_rows = conn.execute(
                    "SELECT p.*, s.last_price FROM positions p"
                    " LEFT JOIN symbols s ON s.symbol = p.symbol"
                    " WHERE p.user_id = ? AND p.qty != 0", (uid,)).fetchall()
                if not pos_rows:
                    continue
                gross = 0.0
                net = 0.0
                for p in pos_rows:
                    price = _mark_price(p, market)
                    gross += price * abs(float(p["qty"]))
                    net += price * float(p["qty"])
                debt = float(fresh["debt"] or 0.0)
                equity = (float(fresh["cash"] or 0.0)
                          + float(fresh["frozen_cash"] or 0.0) + net - debt)
                if gross <= 0 or equity >= gross * config.MAINTENANCE_MARGIN_RATIO - 1e-9:
                    continue
                results.append(_liquidate(conn, fresh, pos_rows, market, gross, equity))
        except Exception as exc:      # 单个账户强平失败不能拖垮行情线程
            print(f"[SimMarket] 强平检查异常 user={uid}: {exc}")
    return results


def _liquidate(conn, account, pos_rows, market: MarketEngine,
               gross: float, equity: float) -> dict:
    """强制平仓（在调用方的事务里执行）：撤单 → 平掉全部持仓（多卖空买）→ 还款。"""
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

    # 2) 逐个平仓：多头市价卖出，空头市价买回（taker 费率），写委托 / 成交 / 盈亏
    net_cash = 0.0        # 平仓净现金流入（卖出回款为正，买入平空为负）
    fee_total = 0.0
    closed = 0
    for p in pos_rows:
        qty = float(p["qty"])
        if abs(qty) <= 1e-12:
            continue
        price = _mark_price(p, market)
        if price <= 0:
            continue
        if qty > 0:
            amount = price * qty
            fee = round(amount * config.TAKER_FEE, 8)
            cash_delta = amount - fee
            side, direction, close_qty = "sell", "long", qty
            realized = (price - float(p["avg_cost"])) * qty - fee
        else:
            close_qty = abs(qty)
            amount = price * close_qty
            fee = round(amount * config.TAKER_FEE, 8)
            cash_delta = -(amount + fee)
            side, direction = "buy", "short"
            realized = (float(p["avg_cost"]) - price) * close_qty - fee
        cur = conn.execute(
            "INSERT INTO orders(user_id, symbol, side, direction, type, price, qty,"
            " filled_qty, avg_fill_price, filled_amount, fee, status, reject_reason,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'filled',?,?,?)",
            (uid, p["symbol"], side, direction, "market", round(price, 8),
             _round_qty(close_qty), _round_qty(close_qty), round(price, 8),
             round(amount, 8), fee, "保证金不足，强制平仓", ts, ts))
        order_id = cur.lastrowid
        conn.execute(
            "INSERT INTO trades(order_id, user_id, symbol, side, price, qty, amount,"
            " fee, liquidity, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (order_id, uid, p["symbol"], side, round(price, 8), _round_qty(close_qty),
             round(amount, 8), fee, "taker", ts))
        conn.execute(
            "UPDATE positions SET qty=0, frozen_qty=0, realized_pnl=realized_pnl+?,"
            " updated_at=? WHERE id=?", (round(realized, 8), ts, p["id"]))
        conn.execute(
            "UPDATE accounts SET realized_pnl = realized_pnl + ? WHERE user_id = ?",
            (round(realized, 8), uid))
        net_cash += cash_delta
        fee_total += fee
        closed += 1

    # 3) 入账 + 还债；资不抵债的差额转成负债（穿仓）
    acc = conn.execute("SELECT * FROM accounts WHERE user_id = ?", (uid,)).fetchone()
    cash = float(acc["cash"] or 0.0) + net_cash
    debt = debt_before
    repay = min(max(0.0, cash), debt)
    cash -= repay
    debt = max(0.0, debt - repay)
    if cash < 0:
        debt += -cash
        cash = 0.0
    conn.execute(
        "UPDATE accounts SET cash = ?, debt = ?, total_fee = total_fee + ?,"
        " last_interest_ts = ?, updated_at = ? WHERE user_id = ?",
        (round(cash, 8), round(debt, 8), round(fee_total, 8),
         0 if debt <= 1e-9 else acc["last_interest_ts"], ts, uid))
    _flow(conn, uid, "liquidation", round(net_cash, 8), round(cash, 8), None,
          f"强制平仓 {closed} 个持仓，还款 {repay:.2f} USDT")
    conn.execute(
        "INSERT INTO audit_logs(actor_id, actor_name, action, detail, created_at)"
        " VALUES(NULL, ?, ?, ?, ?)",
        ("system", "强制平仓",
         f"user={uid} 权益={equity:.2f} 敞口={gross:.2f} 负债={debt_before:.2f} "
         f"平仓净现金={net_cash:.2f} 剩余负债={debt:.2f}", ts))
    return {
        "user_id": uid,
        "closed": closed,
        "proceeds": round(net_cash, 2),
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
        except Exception as exc:
            # 计息失败仍然继续写快照，但要把原因留下。以前这里直接 pass，
            # 快照会悄悄少掉利息，调用方还以为结算是完整的。
            print(f"[SimMarket] 结算前计息失败：{exc}")

        # 1) 行情周期基准：只有跨过「日界」才重置，让 24h 涨跌幅从新的一天起算。
        #    结算周期可能是 1 小时，但「24h 高低」不该每小时清零一次，
        #    所以基准重置跟日期走，快照跟结算周期走，两者解耦。
        #    首次结算不动它，保留种子行情的高低开收，否则一启动全是 0。
        if last and day != db.get_setting("last_settle_day", ""):
            try:
                require_market().reset_period_baseline()
            except Exception as exc:
                print(f"[SimMarket] 结算重置行情基准失败：{exc}")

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
                        " WHERE p.user_id = ? AND p.qty != 0", (uid,)).fetchone()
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

