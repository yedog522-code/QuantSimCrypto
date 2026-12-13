"""模拟撮合引擎：按「订单簿深度」撮合，而不是「看到什么价就成交什么价」。

为什么值得单独写一层
--------------------
大多数回测/模拟盘偷的懒是：信号出来 → 直接按收盘价全量成交。
真实情况是：盘口有价差、有深度，大单一口气吃不完，会分几笔、越吃越贵。
这个差距在小资金、小单量时看不出来，一旦资金放大，回测和实盘就会差出好几个点。

这里用「合成订单簿」把这件事补上：
    * 中间价取最新价，买卖两侧按 spread_bps 展开，逐档加宽
    * 每档的挂单量由 depth_notional 决定，带一点稳定的随机扰动（同一秒内可复现）
    * 吃单按档位逐层成交，成交价就是该档的价格 —— 天然产生滑点
    * 限价单如果没吃完，剩余留在簿子里等价格回来；市价单吃完深度就作废
    * 主动吃单算 taker，被动成交算 maker，费率不同

它不是交易所级的撮合（没有真实对手方、没有排队优先级），
但足以回答一个关键问题：**「我这个策略、这个资金量，在这段行情里到底能不能成交」**。
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass, field

from ..utils import safe_float
from .models import Quote


def _noise(key: str) -> float:
    """稳定伪随机数（0~1）。同一 symbol + 同一秒 + 同一档，结果永远一致。

    用 zlib.crc32 而不是 random，是为了「同一份行情回放两次，撮合结果相同」，
    否则回测没法复现，出了问题也查不出来。
    """
    return (zlib.crc32(key.encode("utf-8")) % 1000) / 1000.0


@dataclass
class BookLevel:
    price: float
    qty: float

    def to_dict(self) -> dict:
        return {"price": round(self.price, 6), "qty": round(self.qty, 6)}


@dataclass
class Book:
    symbol: str
    ts: int
    last: float
    bids: list[BookLevel] = field(default_factory=list)   # 从高到低
    asks: list[BookLevel] = field(default_factory=list)   # 从低到高

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else self.last

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else self.last

    @property
    def spread_bps(self) -> float:
        mid = (self.best_bid + self.best_ask) / 2
        return (self.best_ask - self.best_bid) / mid * 10000 if mid else 0.0

    def to_dict(self, depth: int = 8) -> dict:
        return {
            "symbol": self.symbol,
            "ts": int(self.ts),
            "last": round(self.last, 6),
            "best_bid": round(self.best_bid, 6),
            "best_ask": round(self.best_ask, 6),
            "spread_bps": round(self.spread_bps, 2),
            "bids": [lv.to_dict() for lv in self.bids[:depth]],
            "asks": [lv.to_dict() for lv in self.asks[:depth]],
        }


class MatchingEngine:
    """合成订单簿 + 逐档撮合。无状态，可被回测、纸面通道、实盘验证共用。"""

    def __init__(self, fee_conf: dict | None = None):
        conf = fee_conf or {}
        self.taker_rate = safe_float(conf.get("taker_rate"), 0.0008)
        self.maker_rate = safe_float(conf.get("maker_rate"), 0.0004)
        self.spread_bps = max(0.0, safe_float(conf.get("spread_bps"), 2.0))
        self.depth_levels = max(1, int(safe_float(conf.get("depth_levels"), 6)))
        self.depth_notional = max(100.0, safe_float(conf.get("depth_notional"), 30000.0))

    # ------------------------------------------------------------ 盘口
    def book(self, quote: Quote) -> Book:
        """根据最新价合成一份订单簿。

        中间价用 last；如果行情自带 bid/ask，就用真实的买卖价作为第一档，
        这样接真实交易所时价差不会被我们自己「编」出来。
        """
        last = safe_float(quote.last)
        if last <= 0:
            last = safe_float(quote.bid) or safe_float(quote.ask)
        if last <= 0:
            return Book(symbol=quote.symbol, ts=int(quote.ts), last=0.0)

        half = self.spread_bps / 2 / 10000.0
        step = max(0.5, self.spread_bps) / 10000.0
        tick = max(1e-8, last * 1e-6)

        real_bid = safe_float(quote.bid)
        real_ask = safe_float(quote.ask)
        if real_bid > 0 and real_ask > 0 and real_bid < real_ask:
            base_bid, base_ask = real_bid, real_ask
        else:
            base_bid, base_ask = last * (1 - half), last * (1 + half)

        seed = f"{quote.symbol}|{int(quote.ts)}"
        bids: list[BookLevel] = []
        asks: list[BookLevel] = []
        for i in range(self.depth_levels):
            bid_px = base_bid * (1 - step * i)
            ask_px = base_ask * (1 + step * i)
            # 每档名义深度有 55%~145% 的波动，模拟「有时薄有时厚」
            bid_notional = self.depth_notional * (0.55 + 0.9 * _noise(f"{seed}|b{i}"))
            ask_notional = self.depth_notional * (0.55 + 0.9 * _noise(f"{seed}|a{i}"))
            bids.append(BookLevel(round(max(tick, bid_px), 8), bid_notional / max(bid_px, tick)))
            asks.append(BookLevel(round(max(tick, ask_px), 8), ask_notional / max(ask_px, tick)))

        return Book(symbol=quote.symbol, ts=int(quote.ts), last=last,
                    bids=bids, asks=asks)

    # ------------------------------------------------------------ 撮合
    def match(self, symbol: str, side: str, qty: float, quote: Quote,
              order_type: str = "market", limit_price: float = 0.0,
              liquidity: str = "taker") -> dict:
        """撮合一次，返回成交明细与剩余数量。

        Args:
            symbol:      交易对
            side:        buy / sell
            qty:         本次要成交的数量（已经扣掉之前成交的部分）
            quote:       当前行情
            order_type:  market 市价 / limit 限价
            limit_price: 限价单的价格，市价单传 0
            liquidity:   taker 主动吃单 / maker 挂单被动成交（决定费率）

        返回:
            {"fills": [{"price":..,"qty":..,"liquidity":..}],
             "filled": 累计成交数量, "remaining": 剩余数量,
             "reason": 未完全成交的原因, "book": Book}
        """
        qty = max(0.0, safe_float(qty))
        book = self.book(quote)
        result = {"fills": [], "filled": 0.0, "remaining": qty, "reason": "", "book": book}
        if qty <= 0 or book.last <= 0:
            result["reason"] = "没有可用行情"
            return result

        levels = book.asks if side == "buy" else book.bids
        limit = safe_float(limit_price) if order_type == "limit" else 0.0
        remaining = qty
        seed = f"{symbol}|{int(quote.ts)}|{side}"

        for idx, level in enumerate(levels):
            if remaining <= 1e-12:
                break
            # 限价单只吃「不劣于限价」的档位
            if limit > 0:
                if side == "buy" and level.price > limit + 1e-12:
                    break
                if side == "sell" and level.price < limit - 1e-12:
                    break

            # 这一档实际能拿走多少：档位数量 × 60%~100% 的可得比例
            available = level.qty * (0.6 + 0.4 * _noise(f"{seed}|{idx}"))
            take = min(remaining, available)
            if take <= 1e-12:
                continue
            result["fills"].append({
                "price": round(level.price, 8),
                "qty": round(take, 8),
                "liquidity": liquidity,
            })
            remaining -= take

        result["filled"] = round(qty - remaining, 8)
        result["remaining"] = round(max(0.0, remaining), 8)

        if result["remaining"] > 1e-12:
            if order_type == "market":
                # 市价单不挂在簿子里：吃不完就是吃不完，剩余作废
                result["reason"] = "盘口深度不足，市价单剩余部分作废"
            elif limit > 0:
                result["reason"] = f"限价 {limit:.6f} 未触及，剩余挂单等待成交"
        return result

    # ------------------------------------------------------------ 费用
    def fee(self, amount: float, liquidity: str = "taker") -> float:
        rate = self.maker_rate if liquidity == "maker" else self.taker_rate
        return round(max(0.0, safe_float(amount)) * max(0.0, rate), 8)
