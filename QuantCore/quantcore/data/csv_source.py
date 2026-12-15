"""本地 CSV 行情源。

适合：自己导出历史数据做回测（币安、OKX 都能导出 K 线 CSV）。

目录结构（每个交易对一个文件，文件名就是交易对）：

    data/csv/BTC-USDT.csv
    data/csv/ETH-USDT.csv

文件名里的 `-` 或 `_` 会被当成 `/`，所以 `BTC-USDT.csv` 读出来是 `BTC/USDT`。

文件格式（表头必需，顺序不限）：

    date,open,high,low,close,volume
    2026-01-02 00:00:00,96000,97200,95800,96900,120.5

日期支持 `YYYY-MM-DD HH:MM:SS`、`YYYY-MM-DD`、`YYYY/MM/DD`、`YYYYMMDD`，
也支持直接给 Unix 秒（表头写 ts 或 timestamp）。
"""
from __future__ import annotations

import csv
import os
from datetime import datetime, timezone

from .. import config as cfg_mod
from ..core.models import Bar, Quote
from ..utils import safe_float
from .base import DataSource


def _parse_ts(text: str) -> int:
    text = (text or "").strip()
    if not text:
        return 0
    # 纯数字：Unix 秒 / 毫秒
    if text.isdigit():
        value = int(text)
        return value // 1000 if value > 10_000_000_000 else value
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y%m%d"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    return 0


def _filename_to_symbol(stem: str) -> str:
    name = stem.upper().replace("_", "-")
    if "/" in name:
        return name
    if "-" in name:
        return name.replace("-", "/")
    # 兼容 BTCUSDT 这种写法
    for quote in ("USDT", "USDC", "BUSD", "BTC", "ETH"):
        if name.endswith(quote) and len(name) > len(quote):
            return f"{name[:-len(quote)]}/{quote}"
    return name


class CsvSource(DataSource):
    name = "csv"
    label = "本地 CSV 文件"

    def __init__(self, conf: dict | None = None):
        conf = conf or {}
        root = conf.get("dir", "data/csv")
        if not os.path.isabs(root):
            root = os.path.join(cfg_mod.BASE_DIR, root)
        self.root = root
        os.makedirs(self.root, exist_ok=True)
        self._cache: dict[str, list[Bar]] = {}
        self._names: dict[str, str] = {}
        self._load_all()

    def _load_all(self) -> None:
        for fname in sorted(os.listdir(self.root)):
            path = os.path.join(self.root, fname)
            stem, ext = os.path.splitext(fname)
            if ext.lower() not in (".csv", ".txt") or not os.path.isfile(path):
                continue
            symbol = _filename_to_symbol(stem)
            bars = self._read_file(path)
            if bars:
                self._cache[symbol] = bars
                self._names[symbol] = symbol

    def _read_file(self, path: str) -> list[Bar]:
        bars: list[Bar] = []
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                if not reader.fieldnames:
                    return []
                fields = {name.strip().lower(): name for name in reader.fieldnames
                          if isinstance(name, str)}
                need = ("open", "high", "low", "close")
                if any(k not in fields for k in need):
                    print(f"[csv] 跳过 {os.path.basename(path)}：缺少必需列 {need}")
                    return []
                ts_key = fields.get("date") or fields.get("ts") or fields.get("timestamp") \
                    or fields.get("time")
                if not ts_key:
                    print(f"[csv] 跳过 {os.path.basename(path)}：找不到时间列")
                    return []
                vol_key = fields.get("volume")
                for row in reader:
                    ts = _parse_ts(row.get(ts_key, ""))
                    close = safe_float(row.get(fields["close"]))
                    if not ts or close <= 0:
                        continue
                    open_p = safe_float(row.get(fields["open"]), close)
                    if open_p <= 0:
                        open_p = close
                    high_p = safe_float(row.get(fields["high"]), close)
                    low_p = safe_float(row.get(fields["low"]), close)
                    # 修正脏数据里的高低点倒挂，保证 low <= open/close <= high
                    bars.append(Bar(
                        ts=ts,
                        open=open_p,
                        high=max(high_p, open_p, close),
                        low=min(low_p, open_p, close) if low_p > 0 else min(open_p, close),
                        close=close,
                        volume=safe_float(row.get(vol_key)) if vol_key else 0.0,
                    ))
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            # 单个坏文件（编码错/损坏）只跳过它，不影响其他交易对
            print(f"[csv] 读取 {path} 失败：{exc}")
            return []
        bars.sort(key=lambda b: b.ts)
        return bars

    # ------------------------------------------------------------ 接口实现
    def list_symbols(self) -> list[dict]:
        out = []
        for symbol in sorted(self._cache):
            base, _, quote = symbol.partition("/")
            out.append({
                "symbol": symbol, "name": symbol, "base": base,
                "quote": quote or "USDT", "sector": "", "industry": "",
            })
        return out

    def get_quotes(self, symbols: list[str] | None = None) -> dict[str, Quote]:
        wanted = set(symbols) if symbols else None
        out: dict[str, Quote] = {}
        for symbol, bars in self._cache.items():
            if wanted is not None and symbol not in wanted:
                continue
            last_bar = bars[-1]
            prev = bars[-2].close if len(bars) > 1 else last_bar.open
            out[symbol] = Quote(
                symbol=symbol, name=symbol, last=last_bar.close, prev_close=prev,
                open=last_bar.open, high=last_bar.high, low=last_bar.low,
                volume=last_bar.volume, bid=last_bar.close, ask=last_bar.close,
                ts=last_bar.ts, status="closed",
            )
        return out

    def get_bars(self, symbol: str, limit: int = 500) -> list[Bar]:
        bars = self._cache.get(symbol) or []
        limit = max(1, int(limit))
        return [
            Bar(ts=b.ts, open=b.open, high=b.high, low=b.low,
                close=b.close, volume=b.volume)
            for b in bars[-limit:]
        ]

    def is_live(self) -> bool:
        return False

    def health(self) -> dict:
        return {
            "ok": bool(self._cache),
            "name": self.name,
            "label": self.label,
            "detail": f"{self.root} 下找到 {len(self._cache)} 个交易对",
        }
