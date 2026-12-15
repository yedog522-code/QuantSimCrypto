"""配置加载与保存。

配置存放在项目根目录的 config.json。第一次启动若不存在，会自动生成一份默认配置。
用 JSON 而非 YAML，是为了不引入任何第三方依赖 —— 这个项目从设计上就要求
「只要有 Python 3.9，双击就能跑」。

币圈的默认值和股票版有意不同，注意别照抄：
    * capital 默认 10 万 USDT，不是 100 万人民币
    * 没有 stamp_tax / transfer_fee，改成 taker / maker 两档费率
    * 没有 lot_size = 100，改成 qty_step = 0.0001（小数币量）
"""
from __future__ import annotations

import copy
import json
import os

from .utils import safe_float

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
CSV_DIR = os.path.join(DATA_DIR, "csv")
CUSTOM_STRATEGY_PATH = os.path.join(DATA_DIR, "custom_strategies.json")

# ---------------------------------------------------------------- 默认配置
DEFAULT_CONFIG: dict = {
    "host": "127.0.0.1",
    "port": 8910,
    "auto_open_browser": True,

    # 初始资金（USDT）
    "capital": 100_000.0,

    # ---------------- 杠杆（保证金） ----------------
    # 默认 1 倍 = 不加杠杆，行为与原来完全一致。
    # 杠杆放大「可用购买力」与名义仓位上限（风控比例本身不变），
    # 借款按日计息，权益/持仓市值低于维持保证金率时强制平仓。
    # 最高 100 倍；维持保证金率默认 0.5%（100 倍满仓时初始保证金率 1%，留 2 倍缓冲）。
    # 接 SimMarket 时以交易所账户的杠杆为准（启动会话前会自动同步）。
    "leverage": {
        "default": 1.0,              # 默认杠杆倍数
        "max": 100.0,                # 允许的最大杠杆倍数（受维持保证金率约束，见 leverage_conf）
        "borrow_rate_daily": 0.0005,  # 借款日利率（0.05%/天，年化约 18.25%）
        "maintenance_ratio": 0.005,   # 维持保证金率：权益/持仓市值低于该值强制平仓
    },

    # ---------------- 行情数据源 ----------------
    "data": {
        # mock = 内置模拟行情（离线可用）；simmarket = 接 SimMarket 币交所；csv = 读本地 CSV
        "source": "mock",

        # K 线周期。目前只实现了 1h / 4h / 1d 三种，年化折算会跟着变
        "timeframe": "1h",

        # 模拟行情每隔多少秒推进一根 K 线（加速回放，方便观察策略）
        "mock_bar_seconds": 6,
        # 预生成多少根历史 K 线（2400 根 1h ≈ 100 天）
        "mock_history_bars": 3600,

        "simmarket": {
            "base_url": "http://127.0.0.1:8810",
            "username": "",
            "password": "",
            # 时间加速（币交所调试台）要管理员账号；留空则复用普通账号
            "admin_username": "",
            "admin_password": "",
            "auto_register": True,
            "timeout": 8.0,
            "retries": 2,
        },
        "csv": {
            "dir": "data/csv",
        },
    },

    # ---------------- 交易通道 ----------------
    "broker": {
        # paper = 本地模拟撮合（走订单簿，会部分成交）；simmarket = 把委托转发给币交所
        "type": "paper",
        "simmarket": {
            "base_url": "http://127.0.0.1:8810",
            "username": "",
            "password": "",
            "auto_register": True,
            "timeout": 8.0,
            "retries": 2,
        },
    },

    # ---------------- 风控参数 ----------------
    "risk": {
        "max_positions": 4,          # 最多同时持有几个币种
        "max_position_pct": 0.30,    # 单个币种市值占总资产上限
        "max_order_pct": 0.25,       # 单笔委托金额占总资产上限
        "stop_loss_pct": 0.06,       # 浮亏超过 6% 强制止损（币圈波动大，别设太紧）
        "take_profit_pct": 0.20,     # 浮盈超过 20% 强制止盈
        "trailing_stop_pct": 0.12,   # 从持仓最高点回撤 12% 离场（0 = 关闭）
        "trailing_trigger_pct": 0.10,  # 浮盈超过 10% 后才启用移动止损
        "max_daily_loss_pct": 0.08,  # 当日亏损超过 8% 当天停止开新仓
        "min_cash_pct": 0.05,        # 始终保留 5% 现金
        "qty_step": 0.0001,          # 下单数量最小步长
        "min_notional": 10.0,        # 单笔最小名义金额（USDT），低于这个不下单
    },

    # ---------------- 交易成本 ----------------
    "fees": {
        "taker_rate": 0.0008,    # 吃单 0.08%
        "maker_rate": 0.0004,    # 挂单 0.04%
        "slippage_bps": 4,       # 回测滑点 4 个基点
        "spread_bps": 2,         # 模拟盘口买卖价差 2 个基点
        "depth_levels": 6,       # 订单簿模拟几档
        "depth_notional": 30000, # 每档名义深度（USDT），决定大单会不会打穿
    },

    # ---------------- 引擎 ----------------
    "engine": {
        "tick_interval": 3.0,   # 实盘模式每隔几秒跑一轮
        "warmup_bars": 120,     # 策略需要多少根历史 K 线预热
        "max_logs": 300,        # 前端最多保留多少条日志

        # ---------------- 时间加速（SimMarket 调试台） ----------------
        "clock_sync": True,     # 用市场时间代替本机时间（跨日、熔断、净值点都跟着走）
        "clock_ttl": 3.0,       # 市场时间多久同步一次（秒）
        "reconcile_orders": True,   # 定期把通道侧挂单的成交/撤单同步回本地账本
        "order_ttl_sec": 1800,      # 挂单超过这么多「真实秒」还没成交就自动撤掉
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并进 base 的副本，保留 base 中缺失的默认项。"""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


# 用 --config 指定的配置文件路径。为空表示用默认的 config.json。
# 保存配置时写回这个路径，避免「用 config.simmarket.json 启动，
# 切换数据源却把默认 config.json 覆盖了」。
_ACTIVE_PATH: str | None = None


def load(path: str | None = None) -> dict:
    """读取配置；文件不存在或损坏时回退到默认配置并写回。

    path 为空时读项目根目录的 config.json。想同时维护「离线模拟」和
    「接币交所」两套配置，可以用 --config 指定另一份文件。
    """
    global _ACTIVE_PATH
    target = path or CONFIG_PATH
    if path:
        _ACTIVE_PATH = target
    if not os.path.exists(target):
        if path:
            # 指定的配置文件不存在：不擅自往默认位置写文件，直接用默认值跑
            print(f"[config] 找不到 {path}，使用默认配置")
            return copy.deepcopy(DEFAULT_CONFIG)
        save(copy.deepcopy(DEFAULT_CONFIG))
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        with open(target, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("config.json 根节点必须是对象")
    except Exception as exc:  # 配置坏了不能导致程序起不来
        print(f"[config] 读取失败（{exc}），使用默认配置")
        return copy.deepcopy(DEFAULT_CONFIG)
    return _deep_merge(DEFAULT_CONFIG, raw)


def save(cfg: dict, path: str | None = None) -> None:
    """保存配置。默认写回当前生效的配置文件（见 _ACTIVE_PATH）。"""
    target = path or _ACTIVE_PATH or CONFIG_PATH
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def csv_dir(cfg: dict) -> str:
    """CSV 数据目录，允许配置相对项目根目录的路径。"""
    path = (cfg.get("data", {}).get("csv", {}) or {}).get("dir", "data/csv")
    if not os.path.isabs(path):
        path = os.path.join(BASE_DIR, path)
    os.makedirs(path, exist_ok=True)
    return path


# ---------------------------------------------------------------- 杠杆配置
def leverage_conf(cfg: dict | None) -> dict:
    """读取杠杆配置并做边界兜底，避免配置文件写错把系统带崩。

    - max 夹在 1 ~ 100 之间
    - borrow_rate_daily / maintenance_ratio 不允许为负
    - 有效 max 再受维持保证金率约束：初始保证金率 1/杠杆 至少是维持线的 2 倍
      （默认维持 0.5% → 最高 100 倍；若改成 5% → 自动收紧到 10 倍，避免开仓即强平）
    - default 夹在 1 ~ 有效 max 之间
    """
    raw = (cfg or {}).get("leverage") or {}
    rate = max(0.0, safe_float(raw.get("borrow_rate_daily"), 0.0005))
    maint = max(0.0, min(0.5, safe_float(raw.get("maintenance_ratio"), 0.005)))
    max_lev = max(1.0, min(100.0, safe_float(raw.get("max"), 100.0)))
    if maint > 0:
        max_lev = min(max_lev, 1.0 / (2.0 * maint))
    max_lev = max(1.0, round(max_lev, 2))
    default = safe_float(raw.get("default"), 1.0)
    default = max(1.0, min(max_lev, default))
    return {
        "default": round(default, 2),
        "max": round(max_lev, 2),
        "borrow_rate_daily": rate,
        "maintenance_ratio": maint,
    }


# ---------------------------------------------------------------- 周期换算
# 一根 K 线代表多少秒，以及一年有多少根 —— 年化、夏普都要用
TIMEFRAME_SECONDS = {
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

TIMEFRAME_LABEL = {
    "1h": "1 小时",
    "4h": "4 小时",
    "1d": "1 天",
}


def timeframe(cfg: dict) -> str:
    """规范化 K 线周期，不认识的一律按 1h 处理。"""
    value = str((cfg.get("data", {}) or {}).get("timeframe") or "1h").lower()
    return value if value in TIMEFRAME_SECONDS else "1h"


def bars_per_year(cfg: dict) -> int:
    """一年有多少根 K 线。币圈 24/7，所以是 365 天而不是 252 个交易日。"""
    seconds = TIMEFRAME_SECONDS[timeframe(cfg)]
    return int(365 * 86400 / seconds)
