"""规则化自定义策略：不写代码，也能「编」出一个策略。

为什么做这个
------------
「策略编写」如果只支持改参数，那叫配置，不叫编写。
但让用户在前端直接跑 Python 代码，等于把服务器交给陌生人 —— 不做。

折中方案是把策略拆成「条件表达式」：
    左值  [RSI(14)]  [小于]  右值 [30]
    左值  [收盘价]    [上穿]  右值 [MA(120)]

多个条件用「并且 / 或者」组合，就得到了一个可回测、可实盘的完整策略。
表达力足够覆盖均线、RSI、突破、布林带这些常见玩法，
而且它是**数据**不是代码，能存进 JSON、能校验、能复现。

定义的 JSON 结构：
    {
      "key": "custom_xxx",
      "name": "我的抄底策略",
      "tagline": "一句话说明",
      "entry": {"logic": "and", "rules": [
          {"left": {"kind": "indicator", "name": "rsi", "params": {"period": 14}},
           "op": "<",
           "right": {"kind": "value", "value": 30}}
      ]},
      "exit": {"logic": "or", "rules": [...]}
    }
"""
from __future__ import annotations

import hashlib
import math
import re

from ..core.models import Bar, Signal
from ..engine import indicators as ta
from .base import Strategy

# ---------------------------------------------------------------- 指标库
# 每个指标返回 (series, warmup)：series 与 K 线等长，前几项为 None
def _ma(closes, highs, lows, params):
    period = max(1, int(params.get("period", 20)))
    return ta.sma(closes, period), period


def _ema(closes, highs, lows, params):
    period = max(1, int(params.get("period", 20)))
    return ta.ema(closes, period), period


def _rsi(closes, highs, lows, params):
    period = max(2, int(params.get("period", 14)))
    return ta.rsi(closes, period), period + 1


def _atr(closes, highs, lows, params):
    period = max(1, int(params.get("period", 14)))
    return ta.atr(highs, lows, closes, period), period + 1


def _highest(closes, highs, lows, params):
    period = max(1, int(params.get("period", 20)))
    return ta.highest(highs, period), period


def _lowest(closes, highs, lows, params):
    period = max(1, int(params.get("period", 20)))
    return ta.lowest(lows, period), period


def _change(closes, highs, lows, params):
    period = max(1, int(params.get("period", 1)))
    return ta.roc(closes, period), period + 1


def _macd_hist(closes, highs, lows, params):
    fast = max(2, int(params.get("fast", 12)))
    slow = max(3, int(params.get("slow", 26)))
    signal = max(2, int(params.get("signal", 9)))
    _dif, _dea, hist = ta.macd(closes, fast, slow, signal)
    return hist, slow + signal


def _bb_upper(closes, highs, lows, params):
    period = max(2, int(params.get("period", 20)))
    mult = float(params.get("mult", 2.0))
    _mid, upper, _lower = ta.bollinger(closes, period, mult)
    return upper, period


def _bb_lower(closes, highs, lows, params):
    period = max(2, int(params.get("period", 20)))
    mult = float(params.get("mult", 2.0))
    _mid, _upper, lower = ta.bollinger(closes, period, mult)
    return lower, period


def _volume_ma(closes, highs, lows, params):
    period = max(1, int(params.get("period", 20)))
    return ta.sma(closes, period), period


INDICATORS = {    "price": {"label": "收盘价", "fn": lambda c, h, l, p: (list(c), 1),
              "params": [], "desc": "当前 K 线收盘价"},
    "ma": {"label": "均线 MA", "fn": _ma,
           "params": [{"key": "period", "label": "周期", "default": 20, "min": 1, "max": 500}],
           "desc": "简单移动平均"},
    "ema": {"label": "指数均线 EMA", "fn": _ema,
            "params": [{"key": "period", "label": "周期", "default": 20, "min": 1, "max": 500}],
            "desc": "指数移动平均，对近期价格更敏感"},
    "rsi": {"label": "RSI", "fn": _rsi,
            "params": [{"key": "period", "label": "周期", "default": 14, "min": 2, "max": 60}],
            "desc": "相对强弱，0~100，低于 30 超卖、高于 70 超买"},
    "atr": {"label": "ATR 波幅", "fn": _atr,
            "params": [{"key": "period", "label": "周期", "default": 14, "min": 2, "max": 60}],
            "desc": "平均真实波幅，用来衡量波动大小"},
    "highest": {"label": "N 根最高", "fn": _highest,
                "params": [{"key": "period", "label": "周期", "default": 20, "min": 2, "max": 200}],
                "desc": "最近 N 根 K 线的最高价"},
    "lowest": {"label": "N 根最低", "fn": _lowest,
               "params": [{"key": "period", "label": "周期", "default": 20, "min": 2, "max": 200}],
               "desc": "最近 N 根 K 线的最低价"},
    "change": {"label": "N 根涨跌幅", "fn": _change,
               "params": [{"key": "period", "label": "周期", "default": 1, "min": 1, "max": 100}],
               "desc": "最近 N 根的涨跌幅（%）"},
    "macd_hist": {"label": "MACD 柱", "fn": _macd_hist,
                  "params": [
                      {"key": "fast", "label": "快线", "default": 12, "min": 2, "max": 60},
                      {"key": "slow", "label": "慢线", "default": 26, "min": 3, "max": 120},
                      {"key": "signal", "label": "信号线", "default": 9, "min": 2, "max": 60},
                  ],
                  "desc": "MACD 柱状图，正负代表多空动能"},
    "bb_upper": {"label": "布林上轨", "fn": _bb_upper,
                 "params": [
                     {"key": "period", "label": "周期", "default": 20, "min": 2, "max": 200},
                     {"key": "mult", "label": "倍数", "default": 2.0, "min": 0.5, "max": 4.0},
                 ],
                 "desc": "布林带上轨，价格触及常被视为超买"},
    "bb_lower": {"label": "布林下轨", "fn": _bb_lower,
                 "params": [
                     {"key": "period", "label": "周期", "default": 20, "min": 2, "max": 200},
                     {"key": "mult", "label": "倍数", "default": 2.0, "min": 0.5, "max": 4.0},
                 ],
                 "desc": "布林带下轨，价格触及常被视为超卖"},
}

OPERATORS = {
    ">": {"label": "大于", "needs_prev": False},
    "<": {"label": "小于", "needs_prev": False},
    ">=": {"label": "大于等于", "needs_prev": False},
    "<=": {"label": "小于等于", "needs_prev": False},
    "cross_up": {"label": "上穿", "needs_prev": True},
    "cross_down": {"label": "下穿", "needs_prev": True},
}

MAX_RULES = 8
KEY_RE = re.compile(r"^custom_[a-z0-9]{4,32}$")


class RuleError(ValueError):
    """策略定义不合法。前端会把 message 原样显示给用户。"""


# ---------------------------------------------------------------- 校验
def _operand(raw, field: str) -> dict:
    if not isinstance(raw, dict):
        raise RuleError(f"{field} 必须是一个对象")
    kind = str(raw.get("kind") or "value")
    if kind == "value":
        try:
            value = float(raw.get("value"))
        except (TypeError, ValueError):
            raise RuleError(f"{field} 的数值不合法") from None
        if not math.isfinite(value):
            raise RuleError(f"{field} 的数值不合法")
        return {"kind": "value", "value": value}

    if kind != "indicator":
        raise RuleError(f"{field} 的类型只能是 value 或 indicator")

    name = str(raw.get("name") or "").strip()
    if name not in INDICATORS:
        raise RuleError(f"不认识的指标：{name}")

    raw_params = raw.get("params")
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, dict):
        raise RuleError(f"{field} 的参数格式不对")
    params = {}
    for spec in INDICATORS[name]["params"]:
        try:
            value = float(raw_params.get(spec["key"], spec["default"]))
        except (TypeError, ValueError):
            raise RuleError(f"{field} 的参数 {spec['key']} 不合法") from None
        if not math.isfinite(value):
            raise RuleError(f"{field} 的参数 {spec['key']} 不合法")
        lo, hi = float(spec["min"]), float(spec["max"])
        params[spec["key"]] = max(lo, min(hi, value))
    return {"kind": "indicator", "name": name, "params": params}


def validate_definition(raw: dict) -> dict:
    """校验并规范化一份策略定义。返回可直接保存的干净结构。"""
    if not isinstance(raw, dict):
        raise RuleError("策略定义必须是一个对象")

    name = str(raw.get("name") or "").strip()
    if not (1 <= len(name) <= 24):
        raise RuleError("策略名称请填 1~24 个字")

    def clean_group(group, field: str) -> dict:
        if not isinstance(group, dict):
            raise RuleError(f"{field} 必须是对象")
        logic = str(group.get("logic") or "and").lower()
        if logic not in ("and", "or"):
            raise RuleError(f"{field} 的组合方式只能是 and 或 or")
        rules = group.get("rules")
        if not isinstance(rules, list) or not rules:
            raise RuleError(f"{field} 至少要有一条条件")
        if len(rules) > MAX_RULES:
            raise RuleError(f"{field} 最多 {MAX_RULES} 条条件")
        cleaned = []
        for idx, rule in enumerate(rules, 1):
            if not isinstance(rule, dict):
                raise RuleError(f"{field} 第 {idx} 条条件格式不对")
            op = str(rule.get("op") or "")
            if op not in OPERATORS:
                raise RuleError(f"{field} 第 {idx} 条条件的比较符不合法")
            cleaned.append({
                "left": _operand(rule.get("left"), f"{field} 第 {idx} 条左值"),
                "op": op,
                "right": _operand(rule.get("right"), f"{field} 第 {idx} 条右值"),
            })
        return {"logic": logic, "rules": cleaned}

    entry = clean_group(raw.get("entry"), "买入条件")
    exit_group = clean_group(raw.get("exit"), "卖出条件")

    return {
        "name": name,
        "tagline": str(raw.get("tagline") or "").strip()[:40],
        "description": str(raw.get("description") or "").strip()[:400],
        "entry": entry,
        "exit": exit_group,
    }


def make_key(name: str, existing: set[str] | None = None) -> str:
    """根据名称生成稳定 key；重名时追加序号。"""
    base = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
    key = f"custom_{base}"
    existing = existing or set()
    suffix = 2
    while key in existing:
        key = f"custom_{base}{suffix}"
        suffix += 1
    return key


# ---------------------------------------------------------------- 策略
class RuleStrategy(Strategy):
    """由条件表达式驱动的策略。"""

    custom = True

    def __init__(self, definition: dict, params: dict | None = None):
        self.definition = definition
        self.key = definition["key"]
        self.name = definition["name"]
        self.tagline = definition.get("tagline") or "自定义规则策略"
        self.description = definition.get("description") or self._auto_description()
        self.params_schema = []
        super().__init__(params or {})

    # ------------------------------------------------------------ 描述
    def _auto_description(self) -> str:
        def text(group: dict, verb: str) -> str:
            joiner = " 并且 " if group["logic"] == "and" else " 或者 "
            parts = []
            for rule in group["rules"]:
                parts.append(f"{operand_text(rule['left'])} "
                             f"{OPERATORS[rule['op']]['label']} "
                             f"{operand_text(rule['right'])}")
            return f"{verb}：" + joiner.join(parts) + "。"

        return text(self.definition["entry"], "买入条件") + "\n" + \
            text(self.definition["exit"], "卖出条件")

    def describe(self) -> dict:
        info = super().describe()
        info["definition"] = self.definition
        return info

    @property
    def warmup(self) -> int:
        """所有指标里最长的那个预热期，再加 2 根缓冲。

        直接按参数算，不去真的跑一遍指标 —— 用 3 根假数据跑 EMA(26) 是算不出
        有效值的，容易把 warmup 估小，导致前几根信号失真。
        """
        need = 2
        for group in (self.definition["entry"], self.definition["exit"]):
            for rule in group["rules"]:
                for side in ("left", "right"):
                    operand = rule[side]
                    if operand["kind"] != "indicator":
                        continue
                    params = operand.get("params") or {}
                    name = operand["name"]
                    if name == "macd_hist":
                        span = int(params.get("slow", 26)) + int(params.get("signal", 9))
                    elif name == "price":
                        span = 1
                    else:
                        span = int(params.get("period", 20))
                    need = max(need, span + 2)
        return max(need, 20)

    # ------------------------------------------------------------ 求值
    def _series(self, operand: dict, ctx: tuple, cache: dict):
        """取某个操作数的指标序列。

        两层缓存：
            cache  —— 同一次 evaluate 里左右两侧用到同一个指标时复用；
            _memo  —— 跨 K 线复用。回测会对同一份 bars 反复调用 evaluate，
                      没有这层缓存，布林带这种 O(n×周期) 的指标会被重算上千次，
                      一次回测能卡十几秒。
        """
        if operand["kind"] == "value":
            return None
        name = operand["name"]
        params = operand.get("params") or {}
        cache_key = name + "|" + ",".join(f"{k}={v}" for k, v in sorted(params.items()))
        if cache_key in cache:
            return cache[cache_key]

        symbol, bars, closes, highs, lows = ctx

        def build():
            series, _warm = INDICATORS[name]["fn"](closes, highs, lows, params)
            return series

        series = self._memo(symbol, bars, cache_key, build)
        cache[cache_key] = series
        return series

    @staticmethod
    def _value_at(operand: dict, series, idx: int):
        """取某个操作数在第 idx 根的值。常数直接返回，序列越界返回 None。"""
        if operand["kind"] == "value":
            return float(operand["value"])
        if series is None or idx < 0 or idx >= len(series):
            return None
        return series[idx]

    def _check_rule(self, rule: dict, i: int, ctx: tuple, cache) -> bool:
        left = self._series(rule["left"], ctx, cache)
        right = self._series(rule["right"], ctx, cache)
        op = rule["op"]

        if left is None and right is None:
            return False

        l1 = self._value_at(rule["left"], left, i)
        r1 = self._value_at(rule["right"], right, i)
        if l1 is None or r1 is None:
            return False

        if op == ">":
            return l1 > r1
        if op == "<":
            return l1 < r1
        if op == ">=":
            return l1 >= r1
        if op == "<=":
            return l1 <= r1

        # 交叉类：需要前一根的值
        l0 = self._value_at(rule["left"], left, i - 1)
        r0 = self._value_at(rule["right"], right, i - 1)
        if l0 is None or r0 is None:
            return False
        if op == "cross_up":
            return l0 <= r0 and l1 > r1
        return l0 >= r0 and l1 < r1

    def _group_pass(self, group: dict, i: int, ctx: tuple, cache) -> tuple[bool, int]:
        results = [self._check_rule(rule, i, ctx, cache)
                   for rule in group["rules"]]
        hit = sum(1 for r in results if r)
        passed = all(results) if group["logic"] == "and" else any(results)
        return passed, hit

    # ------------------------------------------------------------ 接口
    def evaluate(self, symbol: str, bars: list[Bar],
                 position: dict | None, index: int = -1) -> Signal | None:
        i = len(bars) - 1 if index < 0 else index
        if i < self.warmup:
            return None

        closes, highs, lows = self._ohlc(symbol, bars)
        ctx = (symbol, bars, closes, highs, lows)
        cache: dict = {}
        price = bars[i].close

        if position is None:
            ok, hit = self._group_pass(self.definition["entry"], i, ctx, cache)
            if ok:
                total = len(self.definition["entry"]["rules"])
                score = 55 + 20 * (hit / max(1, total))
                return self._make(symbol, "buy", score,
                                  f"自定义买入条件满足（{hit}/{total} 条）："
                                  f"{self._summary(self.definition['entry'])}",
                                  price, self.key)
            return None

        ok, hit = self._group_pass(self.definition["exit"], i, ctx, cache)
        if ok:
            total = len(self.definition["exit"]["rules"])
            score = 60 + 15 * (hit / max(1, total))
            return self._make(symbol, "sell", score,
                              f"自定义卖出条件满足（{hit}/{total} 条）："
                              f"{self._summary(self.definition['exit'])}",
                              price, self.key)
        return None

    def _summary(self, group: dict) -> str:
        joiner = " 且 " if group["logic"] == "and" else " 或 "
        parts = []
        for rule in group["rules"][:3]:
            parts.append(f"{operand_text(rule['left'])} {rule['op']} "
                         f"{operand_text(rule['right'])}")
        text = joiner.join(parts)
        if len(group["rules"]) > 3:
            text += " 等"
        return text

    def inspect(self, symbol: str, bars: list[Bar],
                position: dict | None, index: int = -1) -> dict:
        i = len(bars) - 1 if index < 0 else index
        if i < self.warmup:
            return {"state": "数据不足", "detail": f"需要至少 {self.warmup} 根 K 线", "tags": []}

        closes, highs, lows = self._ohlc(symbol, bars)
        ctx = (symbol, bars, closes, highs, lows)
        cache: dict = {}
        group = self.definition["exit"] if position else self.definition["entry"]
        label = "卖出" if position else "买入"
        _ok, hit = self._group_pass(group, i, ctx, cache)
        total = len(group["rules"])
        state = f"{label} {hit}/{total}"
        return {
            "state": state,
            "detail": f"{label}条件已满足 {hit} 条，共 {total} 条（{'且' if group['logic'] == 'and' else '或'}关系）",
            "tags": [self._summary(group)],
        }


def operand_text(operand: dict) -> str:
    """把操作数转成人话，用于自动生成的策略说明。"""
    if operand["kind"] == "value":
        return _fmt(operand["value"])
    name = operand["name"]
    label = INDICATORS[name]["label"]
    params = operand.get("params") or {}
    if not params:
        return label
    if name in ("macd_hist",):
        return (f"{label}({_fmt(params.get('fast'))},{_fmt(params.get('slow'))},"
                f"{_fmt(params.get('signal'))})")
    if name in ("bb_upper", "bb_lower"):
        return f"{label}({_fmt(params.get('period'))},{_fmt(params.get('mult'))})"
    return f"{label}({_fmt(params.get('period'))})"


def _fmt(value) -> str:
    """数字转人话：14.0 显示成 14，0.5 保留 0.5。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:g}"


def indicator_catalog() -> list[dict]:
    """给前端的指标清单。"""
    out = []
    for key, spec in INDICATORS.items():
        out.append({
            "key": key,
            "label": spec["label"],
            "desc": spec["desc"],
            "params": spec["params"],
        })
    return out


def operator_catalog() -> list[dict]:
    return [{"key": k, "label": v["label"]} for k, v in OPERATORS.items()]
