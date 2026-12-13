"""【对接点 ①】行情数据源抽象接口。

只要实现下面 4 个方法，就能把任意行情来源接进本系统：
交易所 WebSocket / REST、币安、OKX、本地数据库、CSV……

实现步骤：
    1. 新建 quantcore/data/your_source.py
    2. class YourSource(DataSource): 实现 4 个抽象方法
    3. 在 quantcore/data/__init__.py 的 build_source() 里加一个分支
    4. config.json 里把 data.source 改成你的名字

约定：
    * 价格单位是计价货币（一般是 USDT），币量是币，时间戳是 Unix 秒。
    * get_bars() 返回的列表必须按时间升序，最后一根是「当前/最新」那根。
    * 数据源只负责取数，不负责交易，也不要做任何缓存以外的副作用。
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..core.models import Bar, Quote


class DataSource(ABC):
    """行情数据源基类。"""

    #: 数据源标识，前端会显示
    name: str = "base"
    #: 中文说明
    label: str = "基础数据源"

    def connect(self) -> None:
        """建立连接（登录、握手、加载文件等）。可选实现。"""
        return None

    def close(self) -> None:
        """释放连接。可选实现。"""
        return None

    @abstractmethod
    def list_symbols(self) -> list[dict]:
        """返回可交易的标的列表。

        每个元素形如：
            {"symbol": "BTC/USDT", "name": "比特币", "base": "BTC",
             "quote": "USDT", "sector": "主流币"}
        sector / industry 可为空字符串。
        """

    @abstractmethod
    def get_quotes(self, symbols: list[str] | None = None) -> dict[str, Quote]:
        """批量取最新报价。

        symbols 为 None 表示取全部标的。
        返回 {symbol: Quote}。取不到的标的直接不出现在结果里，不要抛异常。
        """

    @abstractmethod
    def get_bars(self, symbol: str, limit: int = 500) -> list[Bar]:
        """取最近 limit 根 K 线，按时间升序返回。"""

    def is_live(self) -> bool:
        """是否为实时推送行情。返回 False 时引擎会放慢轮询节奏。"""
        return True

    # ------------------------------------------------------------ 便捷方法
    def get_quote(self, symbol: str) -> Quote | None:
        return self.get_quotes([symbol]).get(symbol)

    def clock(self, force: bool = False) -> dict:
        """交易所时间。不支持的源不用覆写，引擎会自动退回本机时间。"""
        raise NotImplementedError

    def health(self) -> dict:
        """健康检查，接口层用它展示连接状态。"""
        return {"ok": True, "name": self.name, "label": self.label}
