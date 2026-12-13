"""数据层统一出口。"""
from .base import DataSource
from .csv_source import CsvSource
from .mock_source import MockSource
from .simmarket_source import SimMarketSource


def build_source(cfg: dict) -> DataSource:
    """按配置创建行情数据源。

    新增数据源时，在下面加一个分支即可，上层无需改动。
    """
    conf = cfg.get("data", {}) or {}
    kind = (conf.get("source") or "mock").lower()
    timeframe = (conf.get("timeframe") or "1h").lower()
    tf_seconds = {"1h": 3600, "4h": 14400, "1d": 86400}.get(timeframe, 3600)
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
