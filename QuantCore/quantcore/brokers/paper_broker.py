"""纸面交易通道：在本机走订单簿撮合，不下任何真实委托。

这是默认通道，也是学习量化的推荐起点 —— 没有任何资金风险。
撮合规则刻意做得保守：

    * 主动吃单按对手价成交，逐档消耗深度，天然产生滑点
    * 限价单没吃完的部分留在簿子里，等价格回来再成交（算 maker 费率）
    * 市价单吃穿深度就作废，不会无限等
    * 挂单超过 order_ttl_sec 没成交自动撤掉，避免「僵尸挂单」一直占着资金

它和回测引擎用的是同一套成本口径（taker/maker 费率、滑点），
区别只在于：回测按 K 线撮合，纸面按实时报价撮合。
"""
from __future__ import annotations

import itertools
import threading
import time
from typing import Callable

from ..core.matching import MatchingEngine
from ..core.models import Quote
from ..utils import safe_float
from .base import BrokerAdapter, BrokerError


class PaperBroker(BrokerAdapter):
    name = "paper"
    label = "本地订单簿撮合"
    external = False

    def __init__(self, quote_provider: Callable[[str], Quote | None],
                 fee_conf: dict | None = None, ttl_sec: float = 1800.0):
        """quote_provider(symbol) 应返回该交易对的最新报价（含 bid/ask）。"""
        self._quote = quote_provider
        self.fee_conf = fee_conf or {}
        self.matcher = MatchingEngine(fee_conf)
        self.ttl_sec = max(0.0, safe_float(ttl_sec, 1800.0))

        self._open: dict[str, dict] = {}
        self._history: list[dict] = []
        self._seq = itertools.count(1)
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 内部
    def _new_record(self, symbol: str, side: str, qty: float, price: float,
                    order_type: str) -> dict:
        now = int(time.time())
        return {
            "id": f"PB{next(self._seq):06d}",
            "symbol": symbol,
            "side": side,
            "qty": float(qty),
            "price": float(price or 0.0),
            "order_type": order_type,
            "status": "submitted",
            "filled_qty": 0.0,
            "filled_amount": 0.0,
            "avg_price": 0.0,
            "fee": 0.0,
            "reason": "",
            "created_ts": now,
            "updated_ts": now,
            "fills": [],
        }

    def _apply_fills(self, rec: dict, raw_fills: list[dict]) -> None:
        for fill in raw_fills:
            amount = fill["price"] * fill["qty"]
            fee = self.matcher.fee(amount, fill.get("liquidity", "taker"))
            rec["fills"].append({
                "price": round(fill["price"], 8),
                "qty": round(fill["qty"], 8),
                "amount": round(amount, 2),
                "fee": fee,
                "liquidity": fill.get("liquidity", "taker"),
                "ts": int(time.time()),
            })
            rec["filled_qty"] = round(rec["filled_qty"] + fill["qty"], 8)
            rec["filled_amount"] = round(rec["filled_amount"] + amount, 2)
            rec["fee"] = round(rec["fee"] + fee, 8)
        if rec["filled_qty"] > 0:
            rec["avg_price"] = round(rec["filled_amount"] / rec["filled_qty"], 8)
        rec["updated_ts"] = int(time.time())
        if len(rec["fills"]) > 60:
            rec["fills"] = rec["fills"][-60:]

    def _receipt(self, rec: dict) -> dict:
        return {
            "ok": True,
            "broker_order_id": rec["id"],
            "status": rec["status"],
            "filled_qty": round(rec["filled_qty"], 8),
            "filled_amount": round(rec["filled_amount"], 2),
            "price": round(rec["avg_price"], 8),
            "fee": round(rec["fee"], 8),
            "reason": rec.get("reason", ""),
        }

    def _settle(self, rec: dict) -> None:
        """成交完/作废后归档，不再参与后续撮合。"""
        with self._lock:
            self._open.pop(rec["id"], None)
            self._history.append(rec)
            if len(self._history) > 300:
                self._history = self._history[-300:]

    def _update_status(self, rec: dict) -> None:
        if rec["filled_qty"] >= rec["qty"] - 1e-9:
            rec["status"] = "filled"
        elif rec["filled_qty"] > 0:
            rec["status"] = "partial"
        else:
            rec["status"] = "submitted"

    # ------------------------------------------------------------ 接口实现
    def get_account(self) -> dict:
        # 纸面通道本身不持有账户，账本由引擎维护
        return {"cash": 0.0, "total_asset": 0.0, "source": "paper"}

    def get_positions(self) -> list[dict]:
        return []

    def place_order(self, symbol: str, side: str, qty: float,
                    price: float | None = None, order_type: str = "limit",
                    direction: str = "long") -> dict:
        qty = safe_float(qty)
        if qty <= 0:
            raise BrokerError("bad_qty", "委托数量必须大于 0")
        if side not in ("buy", "sell"):
            raise BrokerError("bad_side", "买卖方向不合法")
        order_type = "market" if order_type == "market" else "limit"

        quote = self._quote(symbol)
        if not quote or safe_float(quote.last) <= 0:
            raise BrokerError("no_price", f"{symbol} 没有可用行情，无法撮合")

        rec = self._new_record(symbol, side, qty, safe_float(price), order_type)

        # 市价单等价于「以极差价格吃单」，这里直接用限价 0 表示不限价
        limit = 0.0 if order_type == "market" else safe_float(price)
        if order_type == "limit" and limit <= 0:
            raise BrokerError("bad_price", "限价单必须给出委托价")

        result = self.matcher.match(symbol, side, qty, quote, order_type, limit, "taker")
        self._apply_fills(rec, result["fills"])
        remaining = result["remaining"]

        if order_type == "market":
            if rec["filled_qty"] <= 0:
                raise BrokerError("no_liquidity", "盘口深度不足，市价单无法成交")
            if remaining > 1e-9:
                rec["status"] = "cancelled"
                rec["reason"] = "盘口深度不足，剩余部分作废"
            else:
                rec["status"] = "filled"
            self._settle(rec)
            return self._receipt(rec)

        # 限价单：没吃完就挂进簿子
        self._update_status(rec)
        if rec["status"] == "filled":
            self._settle(rec)
        else:
            with self._lock:
                self._open[rec["id"]] = rec
            rec["reason"] = result["reason"] or "挂单等待成交"
        return self._receipt(rec)

    def cancel_order(self, order_id: str) -> dict:
        with self._lock:
            rec = self._open.pop(str(order_id), None)
        if not rec:
            raise BrokerError("not_found", "找不到可撤的挂单（可能已成交）")
        remaining = max(0.0, rec["qty"] - rec["filled_qty"])
        rec["status"] = "cancelled" if rec["filled_qty"] <= 0 else "partial"
        rec["reason"] = "用户撤单"
        rec["updated_ts"] = int(time.time())
        self._settle(rec)                 # 归档并裁剪历史长度，与成交归档走同一条路
        return {"ok": True, "cancelled_qty": round(remaining, 8)}

    def list_orders(self, limit: int = 50) -> list[dict]:
        with self._lock:
            items = list(self._open.values()) + list(self._history[-max(1, int(limit)):])
        items.sort(key=lambda r: r["created_ts"], reverse=True)
        return items[:max(1, int(limit))]

    # ------------------------------------------------------------ 推进挂单
    def sync_market(self, quotes: dict) -> None:
        """用最新行情推进挂单：价格回来了就成交，超时就撤掉。"""
        if not self._open:
            return
        now = int(time.time())
        with self._lock:
            watch = list(self._open.values())

        for rec in watch:
            quote = quotes.get(rec["symbol"]) if isinstance(quotes, dict) else None
            if quote is None:
                quote = self._quote(rec["symbol"])
            if quote and safe_float(quote.last) > 0:
                remaining = max(0.0, rec["qty"] - rec["filled_qty"])
                if remaining > 1e-9:
                    result = self.matcher.match(
                        rec["symbol"], rec["side"], remaining, quote,
                        "limit", rec["price"], "maker")
                    if result["fills"]:
                        self._apply_fills(rec, result["fills"])
                        self._update_status(rec)
                        if rec["status"] == "filled":
                            self._settle(rec)
                            continue

            if self.ttl_sec > 0 and now - rec["created_ts"] > self.ttl_sec:
                rec["status"] = "cancelled"
                rec["reason"] = f"挂单超过 {int(self.ttl_sec)} 秒未成交，自动撤销"
                rec["updated_ts"] = now
                self._settle(rec)

    def estimate_fee(self, price: float, qty: float, side: str,
                     liquidity: str = "taker") -> float:
        return self.matcher.fee(safe_float(price) * safe_float(qty), liquidity)

    def health(self) -> dict:
        with self._lock:
            return {"ok": True, "name": self.name, "label": self.label,
                    "open_orders": len(self._open)}
