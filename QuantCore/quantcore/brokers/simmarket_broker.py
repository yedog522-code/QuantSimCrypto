"""SimMarket 币交所交易通道。

和纸面通道的区别只有一个：委托真的发到交易所，由交易所的订单簿撮合。
账本仍然由本地引擎维护（按回执入账），这样「本地算的」和「交易所记的」
可以互相核对 —— 这正是「交易验证」要做的事。

状态映射（交易所 → 本地）：
    pending  → submitted
    partial  → partial
    filled   → filled
    cancelled→ cancelled
    rejected → rejected
"""
from __future__ import annotations

from ..exchange_client import ExchangeClient
from ..utils import HttpError, safe_float, safe_int
from .base import BrokerAdapter, BrokerError


def _map_status(status: str) -> str:
    return {
        "pending": "submitted",
        "partial": "partial",
        "filled": "filled",
        "cancelled": "cancelled",
        "rejected": "rejected",
    }.get(str(status or "").lower(), "submitted")


class SimMarketBroker(BrokerAdapter):
    name = "simmarket"
    label = "SimMarket 币交所"
    external = True

    def __init__(self, conf: dict | None = None, fee_conf: dict | None = None):
        self.conf = conf or {}
        self.fee_conf = fee_conf or {}
        self.client = ExchangeClient(conf)

    # ------------------------------------------------------------ 连接
    def connect(self) -> None:
        self.client.login()

    # ------------------------------------------------------------ 账户
    def get_account(self) -> dict:
        try:
            return self.client.get("/api/account")
        except HttpError as exc:
            raise BrokerError(exc.code, f"查询账户失败：{exc.message}") from None

    def get_positions(self) -> list[dict]:
        try:
            account = self.client.get("/api/account")
        except HttpError as exc:
            raise BrokerError(exc.code, f"查询持仓失败：{exc.message}") from None
        return account.get("positions") or []

    def set_leverage(self, leverage: float) -> dict:
        """把杠杆倍数同步到币交所账户（账户以交易所为准）。"""
        try:
            resp = self.client.post("/api/account/leverage",
                                    {"leverage": safe_float(leverage, 1.0)})
        except HttpError as exc:
            raise BrokerError(exc.code, exc.message) from None
        return resp

    # ------------------------------------------------------------ 下单
    def place_order(self, symbol: str, side: str, qty: float,
                    price: float | None = None, order_type: str = "limit",
                    direction: str = "long") -> dict:
        payload = {
            "symbol": symbol,
            "side": side,
            "direction": "short" if direction == "short" else "long",
            "type": "market" if order_type == "market" else "limit",
            "qty": safe_float(qty),
        }
        if payload["type"] == "limit":
            payload["price"] = safe_float(price)
        try:
            resp = self.client.post("/api/orders", payload)
        except HttpError as exc:
            raise BrokerError(exc.code, exc.message) from None

        order = resp.get("order") or {}
        status = _map_status(order.get("status"))
        if status == "rejected":
            raise BrokerError("rejected", order.get("reject_reason") or "交易所拒绝了这笔委托")

        return {
            "ok": True,
            "broker_order_id": str(order.get("id") or ""),
            "status": status,
            "filled_qty": safe_float(order.get("filled_qty")),
            "filled_amount": safe_float(order.get("filled_amount")),
            "price": safe_float(order.get("avg_fill_price")),
            "fee": safe_float(order.get("fee")),
            "reason": order.get("reject_reason") or "",
        }

    def cancel_order(self, order_id: str) -> dict:
        try:
            resp = self.client.post("/api/orders/cancel", {"id": safe_int(order_id, 0)})
        except HttpError as exc:
            raise BrokerError(exc.code, exc.message) from None
        return {"ok": True, "cancelled_qty": safe_float(resp.get("cancelled_qty"))}

    def list_orders(self, limit: int = 50) -> list[dict]:
        try:
            resp = self.client.get(f"/api/orders?limit={int(limit)}")
        except HttpError as exc:
            raise BrokerError(exc.code, f"查询委托失败：{exc.message}") from None
        out = []
        for order in resp.get("items") or []:
            out.append({
                "id": str(order.get("id") or ""),
                "symbol": order.get("symbol"),
                "side": order.get("side"),
                "direction": order.get("direction") or "long",
                "status": _map_status(order.get("status")),
                "filled_qty": safe_float(order.get("filled_qty")),
                "avg_fill_price": safe_float(order.get("avg_fill_price")),
                "filled_amount": safe_float(order.get("filled_amount")),
                "fee": safe_float(order.get("fee")),
                "reject_reason": order.get("reject_reason") or "",
            })
        return out

    def estimate_fee(self, price: float, qty: float, side: str,
                     liquidity: str = "taker") -> float:
        rate = safe_float(self.fee_conf.get("maker_rate"), 0.0004) if liquidity == "maker" \
            else safe_float(self.fee_conf.get("taker_rate"), 0.0008)
        return round(safe_float(price) * safe_float(qty) * rate, 8)

    def health(self) -> dict:
        return self.client.health()
