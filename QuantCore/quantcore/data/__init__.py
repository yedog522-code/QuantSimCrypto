"""数据层统一出口。"""
from .. import config as cfg_mod
from .base import DataSource
from .csv_source import CsvSource
from .mock_source import MockSource
from .simmarket_source import SimMarketSource


def build_source(cfg: dict) -> DataSource:
    """按配置创建行情数据源。

    新增数据源时，在下面加一个分支即可，上层无需改动。
    """
    conf = cfg.get("data", {}) or {}
    kind = str(conf.get("source") or "mock").strip().lower()
    timeframe = str(conf.get("timeframe") or "1h").strip().lower()
    tf_seconds = cfg_mod.TIMEFRAME_SECONDS.get(timeframe, 3600)
    if kind == "simmarket":
        return SimMarketSource(conf.get("simmarket", {}) or {})
    if kind == "csv":
        return CsvSource(conf.get("csv", {}) or {})
    return MockSource(
        bar_seconds=conf.get("mock_bar_seconds", 6),
        history_bars=conf.get("mock_history_bars", 3600),
        timeframe_seconds=tf_seconds,
    )


__all__ = ["DataSource", "MockSource", "CsvSource", "SimMarketSource", "build_source"]
