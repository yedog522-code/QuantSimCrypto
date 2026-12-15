"""SimMarket 配置。

所有可调项都放在这里，不散落在代码里。生产环境会读环境变量，
这个模拟盘就固定几个常量，够用且不容易配错。
"""
from __future__ import annotations

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "simmarket.db")
SCHEMA_PATH = os.path.join(BASE_DIR, "backend", "schema.sql")
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
SECRET_PATH = os.path.join(DATA_DIR, ".secret")

HOST = "127.0.0.1"
PORT = 8810

# 开户初始资金（USDT）
INITIAL_CAPITAL = 100_000.0

# 费率：与 QuantCrypto 默认配置保持一致
TAKER_FEE = 0.0008
MAKER_FEE = 0.0004

# 行情推进间隔（真实秒）
TICK_INTERVAL = 2.0

# 每个 tick 默认推进多少虚拟分钟（0 = 实时）
DEFAULT_STEP_MINUTES = 0.0
MAX_STEP_MINUTES = 1440.0

# 调试台的时间范围约束
#   单次手动步进 / 跳转最多走 30 天；
#   虚拟时间最多领先真实时间 365 天，防止一觉醒来时间跑到 3026 年。
MAX_ADVANCE_MINUTES = 60 * 24 * 30
MAX_OFFSET_DAYS = 365

# 结算：周期长度（虚拟小时）与默认触发方式
#   auto   = 跨过周期边界自动结算（行情 tick 检查 + 时间瞬移后补算）
#   manual = 只能点「立即结算」
SETTLE_PERIOD_OPTIONS = [1, 4, 8, 24]
DEFAULT_SETTLE_PERIOD_HOURS = 24
DEFAULT_SETTLE_MODE = "auto"

# K 线周期（秒）
TIMEFRAME_SECONDS = 3600
# 预生成多少根历史 K 线
SEED_KLINES = 720
# 时间加速 / 步进时，把一段虚拟时间切成不超过该秒数的子步逐点模拟：
# 每个子步都会更新价格并写入 K 线的 open/high/low/close，
# 避免高倍加速时每根 1 小时 K 线只采到一个价格而变成零振幅平线。
KLINE_SUB_STEP_SECONDS = 300.0

# 模拟深度：每档名义金额与档数
DEPTH_NOTIONAL = 30_000.0
DEPTH_LEVELS = 8
SPREAD_BPS = 2.0

# 单笔委托限制
MIN_NOTIONAL = 10.0
MAX_ORDER_NOTIONAL = 2_000_000.0

# ---------------- 杠杆（保证金交易） ----------------
# 账户级杠杆倍数：1 = 不加杠杆，行为与原来完全一致。
# 杠杆只放大「最多能开多大仓位」，不会凭空增加权益：
#   买入名义金额 N 时，自有保证金至少 N / leverage（另加手续费），
#   不够的部分自动借入计入负债，卖出/撤单/找零时用可用现金自动还款。
DEFAULT_LEVERAGE = 1.0
MAX_LEVERAGE = 100.0
# 借款日利率（按虚拟时间计息，0.05% / 天，年化约 18.25%）
BORROW_RATE_DAILY = 0.0005
# 维持保证金率：账户权益 / 持仓市值 低于该比例时强制平仓（权益 = 可用 + 冻结 + 市值 - 负债）
# 默认 0.5%：100 倍满仓时初始保证金率 = 1/100 = 1%，正好是维持线的 2 倍，留出缓冲；
# 如果把它调高，有效杠杆上限会自动收紧（见 effective_max_leverage），避免一开仓就被强平。
MAINTENANCE_MARGIN_RATIO = 0.005


def effective_max_leverage() -> float:
    """当前维持保证金率下真正可用的最大杠杆。

    约束：初始保证金率 1/杠杆 至少是维持保证金率的 2 倍。
    - 默认维持 0.5% → 上限 100 倍
    - 若把维持保证金率改成 5% → 上限自动收紧到 10 倍
    """
    cap = float(MAX_LEVERAGE)
    if MAINTENANCE_MARGIN_RATIO > 0:
        cap = min(cap, 1.0 / (2.0 * MAINTENANCE_MARGIN_RATIO))
    return round(max(1.0, cap), 2)

# 管理员账号（首次启动自动创建）
# 密码留空 = 首次启动随机生成，写在 data/admin_password.txt 里并打印到控制台。
# 这样仓库里不会出现任何固定密码，部署到哪儿都不会「默认密码被扫到」。
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = ""

# 交易对池：与 QuantCrypto 内置模拟行情保持一致，
# 这样两边切换时看到的币种和量级不会突然变。
SYMBOLS: list[tuple[str, str, str, float, float]] = [
    ("BTC/USDT", "比特币", "主流币", 96000.0, 0.0085),
    ("ETH/USDT", "以太坊", "主流币", 3420.0, 0.0110),
    ("SOL/USDT", "Solana", "公链", 208.0, 0.0165),
    ("BNB/USDT", "币安币", "平台币", 705.0, 0.0105),
    ("XRP/USDT", "瑞波币", "支付", 2.42, 0.0150),
    ("DOGE/USDT", "狗狗币", "Meme", 0.382, 0.0210),
    ("ADA/USDT", "艾达币", "公链", 0.94, 0.0160),
    ("AVAX/USDT", "雪崩", "公链", 41.8, 0.0180),
    ("LINK/USDT", "Chainlink", "预言机", 24.6, 0.0155),
    ("DOT/USDT", "波卡", "公链", 8.45, 0.0165),
    ("LTC/USDT", "莱特币", "支付", 112.0, 0.0125),
    ("TON/USDT", "Toncoin", "公链", 6.15, 0.0175),
    ("ARB/USDT", "Arbitrum", "Layer2", 1.08, 0.0205),
    ("OP/USDT", "Optimism", "Layer2", 2.24, 0.0200),
    ("SUI/USDT", "Sui", "公链", 4.62, 0.0225),
    ("PEPE/USDT", "Pepe", "Meme", 0.0000182, 0.0300),
]

SYMBOL_MAP = {row[0]: row for row in SYMBOLS}
