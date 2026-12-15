"""【对接点 ②】交易通道抽象接口。

数据源负责「看行情」，通道负责「下单」。两者独立，可以自由组合：
比如用 SimMarket 看行情 + 本地撮合练手，或者用 CSV 历史行情 + 交易所通道。

实现步骤：
    1. 新建 quantcore/brokers/your_broker.py
    2. class YourBroker(BrokerAdapter): 实现下面几个方法
    3. 在 quantcore/brokers/__init__.py 的 build_broker() 里加分支
    4. config.json 里把 broker.type 改成你的名字

重要约定：
    * 通道**不负责**记账。成交回执返回给引擎，由引擎更新自己的账本，
      这样回测、模拟、实盘三套账的算法完全一致。
    * 回执里的 filled_qty / filled_amount / fee 都是**累计值**，
      引擎按增量入账（booked_qty 记录已入账数量），避免对账时重复记账。
    * 下单失败请抛 BrokerError，带上人能看懂的中文原因，前端会直接展示。
"""
from __future__ import annotations

from abc import ABC, abstractmethod


class BrokerError(Exception):
    """下单/撤单失败。code 用于程序判断，message 用于给人看。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class BrokerAdapter(ABC):
    """交易通道基类。"""

    #: 通道标识
    name: str = "base"
    #: 中文说明
    label: str = "基础通道"
    #: 是否为外部真实通道（True 时前端会显示风险提示）
    external: bool = False

    def connect(self) -> None:
        """建立连接、登录、校验资金账户。可选实现。"""
        return None

    def close(self) -> None:
        return None

    @abstractmethod
    def get_account(self) -> dict:
        """查询通道侧账户。至少返回 {"cash": float, "total_asset": float}。"""

    @abstractmethod
    def get_positions(self) -> list[dict]:
        """查询通道侧持仓。元素至少包含 symbol / qty / avg_cost。"""

    @abstractmethod
    def place_order(self, symbol: str, side: str, qty: float,
                    price: float | None = None, order_type: str = "limit",
                    direction: str = "long") -> dict:
        """下单。direction: long 做多 / short 做空（默认 long）。返回成交回执：

            {"ok": True, "status": "filled", "filled_qty": 0.01,
             "filled_amount": 960.0, "price": 96000.0, "fee": 0.77,
             "broker_order_id": "...", "reason": ""}

        status 取值：filled / partial / submitted / cancelled / rejected。
        未成交（挂单中）时用 submitted，filled_qty 可为 0。
        """

    @abstractmethod
    def cancel_order(self, order_id: str) -> dict:
        """撤单。返回 {"ok": True, "cancelled_qty": ...} 或抛 BrokerError。"""

    @abstractmethod
    def list_orders(self, limit: int = 50) -> list[dict]:
        """查询通道侧委托列表（用于对账）。"""

    def sync_market(self, quotes: dict) -> None:
        """把最新行情喂给通道（纸面撮合用它推进挂单成交）。

        远程通道不需要实现：交易所自己会撮合。
        """
        return None

    def estimate_fee(self, price: float, qty: float, side: str,
                     liquidity: str = "taker") -> float:
        return 0.0

    def health(self) -> dict:
        return {"ok": True, "name": self.name, "label": self.label}
