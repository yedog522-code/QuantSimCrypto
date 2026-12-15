"""账户存档：data/state.json 的读写。

为什么要单独一层
----------------
以前落盘是直接在 live.py 里 `open(path, "w")` + `json.dump`，有两个坑：

1. **写一半崩了会留下半截 JSON**，下次启动读到坏文件，账户直接丢失。
   这里改成「写临时文件 → fsync → os.replace」，替换是原子的，
   要么是旧存档，要么是新存档，不会出现半个文件。
2. **格式散落在各处**，读的人不知道有哪些字段。这里统一加 version，
   老存档（没有 version 字段）也能读，只是少几个字段而已。

存档不是账本
------------
真正的账在 Portfolio 里，这里只负责「把它冻成 JSON 再解冻」。
解冻失败一律返回 None —— 宁可当新账户重开，也不要拿脏数据去交易。
"""
from __future__ import annotations

import json
import os
import tempfile

from .. import config as cfg_mod

# 2 = 增加 trade_log / day_start_asset / order_seq；1 = 只有 account + equity
STATE_VERSION = 2


def state_path() -> str:
    """存档路径。每次现取，测试里可以临时改 cfg_mod.STATE_PATH。"""
    return cfg_mod.STATE_PATH


def save(payload: dict) -> bool:
    """原子写入存档。成功返回 True，失败返回 False（绝不抛异常）。

    为什么吞掉异常：落盘失败是「少了一份保险」，不该让正在跑的引擎崩掉。
    """
    try:
        target = state_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        data = dict(payload)
        data["version"] = STATE_VERSION
        fd, tmp = tempfile.mkstemp(prefix="state-", suffix=".tmp",
                                   dir=os.path.dirname(target))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())      # 断电/强杀时至少保证内容已落盘
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True
    except Exception:
        return False


def load() -> dict | None:
    """读取存档。文件不存在、坏掉、不是对象，一律返回 None。"""
    try:
        target = state_path()
        if not os.path.isfile(target):
            return None
        with open(target, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return None
        return raw
    except Exception:
        return None


def load_account() -> tuple[dict, dict] | None:
    """便捷读法：返回 (存档全文, account 段)。没有可用存档时返回 None。"""
    raw = load()
    if not raw:
        return None
    account = raw.get("account")
    if not isinstance(account, dict):
        return None
    return raw, account
