"""通道层统一出口。"""
from typing import Callable

from ..core.models import Quote
from .base import BrokerAdapter, BrokerError
from .paper_broker import PaperBroker
from .simmarket_broker import SimMarketBroker


def build_broker(cfg: dict,
                 quote_provider: Callable[[str], Quote | None]) -> BrokerAdapter:
    """按配置创建交易通道。

    quote_provider 只有纸面通道需要（它要拿最新价来撮合）。
    """
    conf = cfg.get("broker", {}) or {}
    kind = (conf.get("type") or "paper").lower()
    fee_conf = cfg.get("fees", {}) or {}
    ttl = (cfg.get("engine", {}) or {}).get("order_ttl_sec", 1800)

    if kind == "simmarket":
        return SimMarketBroker(conf.get("simmarket", {}) or {}, fee_conf)
    return PaperBroker(quote_provider, fee_conf, ttl_sec=ttl)


__all__ = ["BrokerAdapter", "BrokerError", "PaperBroker", "SimMarketBroker", "build_broker"]
