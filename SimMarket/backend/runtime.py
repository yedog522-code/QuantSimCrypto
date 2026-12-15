"""运行时单例：行情引擎和时钟。

路由、撮合、行情线程都要用到同一份实例。
放在这里而不是用全局变量到处 import，是为了让依赖关系一眼看清：
server 启动时创建，其他模块只读。
"""
from __future__ import annotations

from .clock import ExchangeClock
from .market import MarketEngine


class Runtime:
    clock: ExchangeClock | None = None
    market: MarketEngine | None = None
    version = "1.0.0"


RT = Runtime()


def require_market() -> MarketEngine:
    if RT.market is None:
        raise RuntimeError("行情引擎尚未启动")
    return RT.market


def require_clock() -> ExchangeClock:
    if RT.clock is None:
        raise RuntimeError("交易所时钟尚未启动")
    return RT.clock
