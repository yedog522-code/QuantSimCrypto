"""策略层统一出口与注册表。

新增内置策略时，只需 import 进来并加进 STRATEGY_CLASSES 列表。
前端会自动从 params_schema 生成参数表单，不用改前端代码。

自定义策略（规则化）存在 data/custom_strategies.json，和内置策略一起出现在
/api/strategies 里。对上层引擎来说两者没有区别，都是 Strategy 实例。
"""
from __future__ import annotations

import json
import os
import threading

from .. import config as cfg_mod
from .base import Strategy
from .breakout import BreakoutStrategy
from .ma_cross import MaCrossStrategy
from .rsi_reversion import RsiReversionStrategy
from .rule_engine import (RuleError, RuleStrategy, indicator_catalog, make_key,
                          operator_catalog, validate_definition)

STRATEGY_CLASSES: list[type[Strategy]] = [
    MaCrossStrategy,
    RsiReversionStrategy,
    BreakoutStrategy,
]

_REGISTRY: dict[str, type[Strategy]] = {cls.key: cls for cls in STRATEGY_CLASSES}

_LOCK = threading.RLock()
_CUSTOM_CACHE: list[dict] | None = None


# ---------------------------------------------------------------- 自定义策略存储
def _path() -> str:
    return cfg_mod.CUSTOM_STRATEGY_PATH


def _example_path() -> str:
    return os.path.join(cfg_mod.DATA_DIR, "custom_strategies.example.json")


def _seed_if_missing() -> None:
    """第一次运行时，把示例策略复制过来。

    目的不是「替用户做决定」，而是让「编写策略」这个功能一打开就有东西可看：
    一个空的策略列表会让人以为要自己从零写代码。
    """
    path = _path()
    if os.path.exists(path):
        return
    example = _example_path()
    if not os.path.exists(example):
        return
    try:
        with open(example, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        items = [item for item in (raw.get("items") or []) if isinstance(item, dict)]
        if items:
            _write_file(items)
    except Exception as exc:
        print(f"[strategies] 示例策略初始化失败（{exc}），忽略")


def _read_file() -> list[dict]:
    _seed_if_missing()
    path = _path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as exc:
        print(f"[strategies] 自定义策略读取失败（{exc}），按空处理")
        return []
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict) or not item.get("key"):
            continue
        out.append(item)
    return out


def _write_file(items: list[dict]) -> None:
    path = _path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"items": items}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_custom(force: bool = False) -> list[dict]:
    global _CUSTOM_CACHE
    with _LOCK:
        if _CUSTOM_CACHE is None or force:
            _CUSTOM_CACHE = _read_file()
        return list(_CUSTOM_CACHE)


def _persist(items: list[dict]) -> None:
    global _CUSTOM_CACHE
    with _LOCK:
        _CUSTOM_CACHE = list(items)
        _write_file(_CUSTOM_CACHE)


def create_custom(raw: dict) -> dict:
    """新建一个自定义策略，返回保存后的定义。"""
    clean = validate_definition(raw)
    with _LOCK:
        items = load_custom(force=True)
        existing = {item["key"] for item in items}
        key = make_key(clean["name"], existing)
        definition = {"key": key, **clean}
        items.append(definition)
        _persist(items)
    return definition


def update_custom(key: str, raw: dict) -> dict:
    clean = validate_definition(raw)
    with _LOCK:
        items = load_custom(force=True)
        for idx, item in enumerate(items):
            if item["key"] == key:
                items[idx] = {"key": key, **clean}
                _persist(items)
                return items[idx]
    raise RuleError("策略不存在，可能已被删除")


def delete_custom(key: str) -> None:
    with _LOCK:
        items = load_custom(force=True)
        remain = [item for item in items if item["key"] != key]
        if len(remain) == len(items):
            raise RuleError("策略不存在，可能已被删除")
        _persist(remain)


def get_custom(key: str) -> dict | None:
    for item in load_custom():
        if item["key"] == key:
            return item
    return None


# ---------------------------------------------------------------- 注册表
def list_strategies() -> list[dict]:
    """给前端的策略清单（含参数定义）。内置在前，自定义在后。"""
    out = [cls().describe() for cls in STRATEGY_CLASSES]
    for item in load_custom():
        try:
            out.append(RuleStrategy(item).describe())
        except Exception as exc:      # 单个坏定义不能拖垮整个列表
            print(f"[strategies] 跳过损坏的自定义策略 {item.get('key')}：{exc}")
    return out


def get_strategy(key: str, params: dict | None = None) -> Strategy:
    """按 key 创建策略实例；key 不认识时回退到第一个内置策略。"""
    cls = _REGISTRY.get(key)
    if cls:
        return cls(params or {})
    definition = get_custom(key)
    if definition:
        return RuleStrategy(definition, params or {})
    return STRATEGY_CLASSES[0](params or {})


def has_strategy(key: str) -> bool:
    return key in _REGISTRY or get_custom(key) is not None


def is_custom(key: str) -> bool:
    return get_custom(key) is not None


__all__ = [
    "Strategy", "MaCrossStrategy", "RsiReversionStrategy", "BreakoutStrategy",
    "RuleStrategy", "RuleError", "STRATEGY_CLASSES", "list_strategies",
    "get_strategy", "has_strategy", "is_custom",
    "create_custom", "update_custom", "delete_custom", "get_custom", "load_custom",
    "indicator_catalog", "operator_catalog", "validate_definition",
]
