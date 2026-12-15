"""【对接点 ③】策略抽象接口。

写一个自己的策略只需要三步：
    1. 新建 quantcore/strategies/your_strategy.py
    2. 继承 Strategy，声明 key / name / params_schema，实现 evaluate()
    3. 在 quantcore/strategies/__init__.py 的 STRATEGY_CLASSES 里登记

策略只负责「看到什么行情、给出什么建议」，不碰钱、不碰下单。
仓位多大、要不要止损、能不能买，全部由风控层决定。
这样策略可以随便换，风控标准始终一致。

不想写 Python 也可以：前端「自定义策略」用规则组合（指标 + 比较符 + 逻辑与或）
就能拼出一个策略，保存后和内置策略一样能回测、能跑模拟盘。
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..core.models import Bar, Signal


class Strategy(ABC):
    """策略基类。"""

    #: 唯一标识，配置里用它选策略
    key: str = "base"
    #: 显示名称
    name: str = "基础策略"
    #: 一句话说明（前端卡片上显示）
    tagline: str = ""
    #: 详细说明（前端展开时显示）
    description: str = ""
    #: 参数定义，前端据此自动生成表单
    params_schema: list[dict] = []
    #: 是否由用户自定义（前端用来区分「内置」和「我的策略」）
    custom: bool = False

    def __init__(self, params: dict | None = None):
        self.params = self._merge_params(params or {})
        # 指标序列缓存（见 _memo）。实例创建时初始化，避免每次调用都查 __dict__
        self._memo_cache: dict = {}

    # ------------------------------------------------------------ 参数
    def _merge_params(self, params: dict) -> dict:
        merged = {p["key"]: p.get("default") for p in self.params_schema}
        for key, value in params.items():
            if key in merged:
                merged[key] = value
        return merged

    def get(self, key: str, default=None):
        return self.params.get(key, default)

    @property
    def warmup(self) -> int:
        """需要多少根历史 K 线才能开始出信号。"""
        return 60

    def describe(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "tagline": self.tagline,
            "description": self.description,
            "params_schema": self.params_schema,
            "params": self.params,
            "warmup": self.warmup,
            "custom": self.custom,
        }

    # ------------------------------------------------------------ 核心
    @abstractmethod
    def evaluate(self, symbol: str, bars: list[Bar],
                 position: dict | None, index: int = -1) -> Signal | None:
        """评估一个币种，返回信号或 None（不动）。

        Args:
            symbol:   交易对，如 BTC/USDT
            bars:     按时间升序的 K 线，最后一根是「当前」
            position: 当前持仓 {"qty": float, "avg_cost": float, "pnl_pct": float}，
                      没有持仓传 None
            index:    要评估哪一根 K 线，默认最后一根。回测时引擎会指定

        返回:
            Signal(action='buy' 或 'sell', score=0~100, reason='中文原因')
            score 越高表示信号越强，全自动模式会按 score 排序选币。

        重要：只能用到 index 及之前的数据。用 index 之后的数据就是「未来函数」，
        回测会漂亮得离谱，实盘一分钱都赚不到。
        """

    # ------------------------------------------------------------ 观察
    def inspect(self, symbol: str, bars: list[Bar],
                position: dict | None, index: int = -1) -> dict:
        """返回该币种当前的技术状态摘要，供前端「扫描面板」展示。

        这不是交易逻辑，只是让人看懂「策略现在在等什么」。
        返回形如：
            {"state": "多头排列", "detail": "MA5 在 MA20 上方 0.53%，等待死叉",
             "tags": ["MA5=10.20", "MA20=10.25"]}
        不实现则返回空字典，前端会显示「—」。
        """
        return {}

    # ------------------------------------------------------------ 工具
    @staticmethod
    def _closes(bars: list[Bar]) -> list[float]:
        return [b.close for b in bars]

    def _ohlc(self, symbol: str, bars: list[Bar]):
        """取出收盘 / 最高 / 最低序列（带缓存）。

        别小看这三个列表：回测里每根 K 线都要用一次，
        每次现算就是 O(n²)，1500 根 × 16 个币种能白白多跑两秒。
        """
        closes = self._memo(symbol, bars, "closes", lambda: [b.close for b in bars])
        highs = self._memo(symbol, bars, "highs", lambda: [b.high for b in bars])
        lows = self._memo(symbol, bars, "lows", lambda: [b.low for b in bars])
        return closes, highs, lows

    def _memo(self, symbol: str, bars: list[Bar], tag: str, builder):
        """指标序列缓存。

        回测时引擎会拿着同一份 bars 反复调用 evaluate(index=i)，
        如果每根 K 线都把整段均线重算一遍，1000 根 × 16 个币种就是
        几千万次浮点运算 —— 界面点一下要等十秒，没人受得了。

        这里按「同一份 bars + 同一个指标」缓存结果。key 里带上首尾时间戳和
        最后一根收盘价，是为了防止对象地址被回收复用后拿到别的币种的旧数据。
        """
        if not bars:
            return builder()
        cache = self._memo_cache
        key = (symbol, id(bars), len(bars), bars[0].ts, bars[-1].ts,
               bars[-1].close, tag)
        hit = cache.get(key)
        if hit is not None:
            return hit
        value = builder()
        # 淘汰策略要「慢慢丢」，不能一刀清空：
        # 16 个币种 × 若干指标很容易超过 96 条，一超就全清会导致缓存抖动，
        # 反而比不缓存更慢（布林带策略因此从 3 秒变成 35 秒，踩过坑）。
        if len(cache) > 400:
            for stale in list(cache.keys())[:120]:
                cache.pop(stale, None)
        cache[key] = value
        return value

    @staticmethod
    def _make(symbol: str, action: str, score: float, reason: str,
              price: float, strategy_key: str) -> Signal:
        return Signal(
            symbol=symbol,
            action=action,
            score=max(0.0, min(100.0, score)),
            reason=reason,
            strategy=strategy_key,
            price=price,
        )


def classify_signal(signal: Signal | None, position: dict | None) -> str | None:
    """按当前持仓方向判断信号属于哪类动作；不合法/无需处理时返回 None。

    返回 buy（开多）/ sell（平多）/ short（开空）/ cover（平空）。
    回测与实盘共用这一条规则，避免两边对同一信号的判断不一致。
    """
    if not signal:
        return None
    action = (signal.action or "").lower()
    direction = position.get("direction") if position else None
    if action == "sell" and direction == "long":
        return "sell"
    if action == "cover" and direction == "short":
        return "cover"
    if action == "buy" and not position:
        return "buy"
    if action == "short" and not position:
        return "short"
    return None
