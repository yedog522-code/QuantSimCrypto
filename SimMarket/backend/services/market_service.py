"""行情服务：把行情引擎的输出整理成前端和量化系统要的形状。"""
from __future__ import annotations

from .. import config
from ..errors import ApiError
from ..market import MarketEngine


def symbols(market: MarketEngine) -> list[dict]:
    return market.symbols()


def quotes(market: MarketEngine, symbols_text: str = "") -> list[dict]:
    wanted = None
    if symbols_text:
        wanted = [s.strip() for s in symbols_text.split(",") if s.strip()]
    return market.quotes(wanted)


def quote(market: MarketEngine, symbol: str) -> dict:
    items = market.quotes([symbol])
    if not items:
        raise ApiError(f"没有这个交易对：{symbol}", 404, "bad_symbol")
    return items[0]


def klines(market: MarketEngine, symbol: str, limit: int = 300) -> dict:
    if symbol not in config.SYMBOL_MAP:
        raise ApiError(f"没有这个交易对：{symbol}", 404, "bad_symbol")
    limit = max(10, min(int(limit), 1500))
    bars = market.klines(symbol, limit)
    if not bars:
        raise ApiError("该交易对暂无 K 线", 404, "no_data")
    return {"symbol": symbol, "items": bars}


def depth(market: MarketEngine, symbol: str) -> dict:
    if symbol not in config.SYMBOL_MAP:
        raise ApiError(f"没有这个交易对：{symbol}", 404, "bad_symbol")
    return market.book(symbol)


def overview(market: MarketEngine) -> dict:
    return market.overview()


def trading_config() -> dict:
    """交易规则，前端用来显示费率和最小下单金额。"""
    return {
        "taker_fee": config.TAKER_FEE,
        "maker_fee": config.MAKER_FEE,
        "min_notional": config.MIN_NOTIONAL,
        "max_order_notional": config.MAX_ORDER_NOTIONAL,
        "timeframe": "1h",
        "quote_currency": "USDT",
    }
