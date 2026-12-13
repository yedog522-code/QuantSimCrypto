"""QuantCrypto —— 面向虚拟货币的量化策略模拟与交易验证平台。

分层结构（自上而下依赖，绝不反向依赖）：

    frontend/              用户界面（浏览器，纯原生）
        ↓ HTTP
    quantcore/api/         接口层：把引擎能力暴露成 REST
        ↓
    quantcore/engine/      引擎层：风控 / 回测 / 模拟实盘调度 / 绩效统计
        ↓
    quantcore/strategies/  策略层：内置策略 + 规则化自定义策略
    quantcore/data/        数据层：行情来源（可替换）
    quantcore/brokers/     通道层：撮合去处（可替换）
        ↓
    quantcore/core/        内核：数据模型、账户账本、市场时钟、撮合引擎
    quantcore/config.py    配置
    quantcore/utils.py     通用工具

与股票版 QuantCore 的差异，集中在「市场规则」这一层，而不是架构：

    * 24/7 连续交易，没有收盘、没有涨跌停、没有 T+1
    * 币量是小数（0.0001 BTC 也能买），不是整手
    * 手续费分 taker / maker 两档，没有印花税、过户费
    * 撮合按「订单簿深度」模拟部分成交，挂单会留在簿子里等价格回来
    * 年化按 365 天折算，而不是 252 个交易日

其余部分（策略接口、风控口径、回测与实盘共用一套账本）刻意与股票版保持一致，
这样从股票迁移过来的人不用重新学一遍。
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
