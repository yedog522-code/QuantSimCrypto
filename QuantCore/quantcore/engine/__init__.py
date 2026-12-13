"""引擎层。

这里刻意不在包初始化时导入子模块，避免与 strategies 包形成循环导入
（strategies 需要 engine.indicators，而 engine.backtest 又需要 strategies.base）。
需要引擎类时请直接导入具体模块，例如：

    from quantcore.engine.backtest import BacktestEngine
    from quantcore.engine.live import LiveEngine
"""

__all__ = ["RiskManager", "BacktestEngine", "run_backtest", "LiveEngine",
           "compute_metrics"]


def __getattr__(name):
    """按需加载，兼顾 `from quantcore.engine import LiveEngine` 这种写法。"""
    if name == "RiskManager":
        from .risk import RiskManager
        return RiskManager
    if name in ("BacktestEngine", "run_backtest"):
        from . import backtest
        return getattr(backtest, name)
    if name == "LiveEngine":
        from .live import LiveEngine
        return LiveEngine
    if name == "compute_metrics":
        from .metrics import compute_metrics
        return compute_metrics
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
