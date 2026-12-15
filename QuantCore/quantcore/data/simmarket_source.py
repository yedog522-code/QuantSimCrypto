"""SimMarket 币交所行情源。

它和 mock 源实现同一个接口，上层引擎完全不知道换了一家数据源。
切换只需要改 config.json 里的 data.source = "simmarket"。

时间加速也在这里：币交所的调试台能把时间拧快，
本系统接上这个旋钮后，界面左下角会多出一块「时间加速」面板。
"""
from __future__ import annotations

import time
from urllib.parse import quote

from ..core.models import Bar, Quote
from ..exchange_client import ExchangeClient
from ..utils import HttpError, safe_float
from .base import DataSource

DEFAULT_PRESETS = [
    {"label": "实时", "value": 0},
    {"label": "60×", "value": 60},
    {"label": "300×", "value": 300},
    {"label": "900×", "value": 900},
    {"label": "3600×", "value": 3600},
]
DEFAULT_LIMITS = {"min": 0, "max": 1440}


class SimMarketSource(DataSource):
    name = "simmarket"
    label = "SimMarket 币交所"

    def __init__(self, conf: dict | None = None):
        conf = conf or {}
        self.conf = conf
        self.client = ExchangeClient(conf)
        # 时间加速要管理员权限，而行情/下单只需要普通账号。
        # 所以这里单独准备一个管理员客户端：没配就退回普通账号，
        # 界面上会显示「需要管理员账号」，行情和下单完全不受影响。
        admin_user = str(conf.get("admin_username") or "").strip()
        admin_pass = str(conf.get("admin_password") or "").strip()
        self.has_admin = bool(admin_user and admin_pass)
        self.admin_client = None
        if self.has_admin:
            admin_conf = dict(conf)
            admin_conf["username"] = admin_user
            admin_conf["password"] = admin_pass
            admin_conf["auto_register"] = False
            self.admin_client = ExchangeClient(admin_conf)
        self._symbols: list[dict] = []
        self._clock_cache: dict = {}
        self._clock_at = 0.0
        self.version = ""

    # ------------------------------------------------------------ 连接
    def connect(self) -> None:
        self.client.login()
        self._load_symbols()

    def _load_symbols(self) -> None:
        resp = self.client.get("/api/market/symbols")
        items = resp.get("items") or []
        self._symbols = [item for item in items if item.get("symbol")]
        self.version = str(resp.get("version") or "")

    def close(self) -> None:
        return None

    # ------------------------------------------------------------ 行情
    def list_symbols(self) -> list[dict]:
        if not self._symbols:
            try:
                self._load_symbols()
            except HttpError:
                return []
        out = []
        for item in self._symbols:
            symbol = item["symbol"]
            base, _, quote_coin = symbol.partition("/")
            out.append({
                "symbol": symbol,
                "name": item.get("name") or symbol,
                "base": item.get("base") or base,
                "quote": item.get("quote") or (quote_coin or "USDT"),
                "sector": item.get("sector", ""),
                "industry": item.get("sector", ""),
                "last": safe_float(item.get("last")),
                "change_pct": safe_float(item.get("change_pct")),
            })
        return out

    def get_quotes(self, symbols: list[str] | None = None) -> dict[str, Quote]:
        query = ""
        if symbols:
            query = "?symbols=" + quote(",".join(symbols), safe="")
        resp = self.client.get(f"/api/market/quotes{query}")
        out: dict[str, Quote] = {}
        for item in resp.get("items") or []:
            symbol = str(item.get("symbol") or "")
            if not symbol:
                continue
            out[symbol] = Quote(
                symbol=symbol,
                name=item.get("name") or "",
                last=safe_float(item.get("last")),
                prev_close=safe_float(item.get("prev_close")),
                open=safe_float(item.get("open")),
                high=safe_float(item.get("high")),
                low=safe_float(item.get("low")),
                volume=safe_float(item.get("volume")),
                bid=safe_float(item.get("bid")),
                ask=safe_float(item.get("ask")),
                ts=int(safe_float(item.get("ts"))),
                status=str(item.get("status") or "trading"),
            )
        return out

    def get_bars(self, symbol: str, limit: int = 500) -> list[Bar]:
        path = f"/api/market/klines?symbol={quote(symbol, safe='')}&limit={int(limit)}"
        resp = self.client.get(path)
        bars = [Bar.from_dict(item) for item in (resp.get("items") or [])]
        bars.sort(key=lambda b: b.ts)
        return bars

    def is_live(self) -> bool:
        return True

    # ------------------------------------------------------------ 交易所时间
    def clock(self, force: bool = False) -> dict:
        # 交易所时间必须短缓存：加速档位一开，虚拟时间每 2 秒就跳一大截，
        # 缓存太久界面会显示「时间不动了」，让人以为加速没生效。
        now = time.time()
        if not force and self._clock_cache and now - self._clock_at < 1.2:
            return self._clock_cache
        # 有管理员账号就用管理员的身份读，这样返回的 admin 标记才是 true，
        # 界面上的加速按钮才会亮起来。
        client = self.admin_client or self.client
        info = client.get("/api/market/clock")
        info.setdefault("available", True)
        info.setdefault("presets", DEFAULT_PRESETS)
        info.setdefault("limits", DEFAULT_LIMITS)
        self._clock_cache = info
        self._clock_at = now
        return info

    def _clock_action(self, action: str, **kwargs) -> dict:
        if not self.admin_client:
            raise HttpError(403, "need_admin",
                            "时间加速需要管理员账号：请在 config.json 的 "
                            "data.simmarket 里填写 admin_username / admin_password")
        payload = {"action": action}
        payload.update(kwargs)
        resp = self.admin_client.post("/api/market/clock", payload)
        self._clock_cache = {}
        return resp

    def set_time_speed(self, minutes) -> dict:
        return self._clock_action("set_speed", minutes=safe_float(minutes))

    def step_time(self, minutes=30) -> dict:
        return self._clock_action("step", minutes=safe_float(minutes, 30.0))

    def jump_time(self, at: str) -> dict:
        return self._clock_action("jump", at=str(at or ""))

    def reset_time(self) -> dict:
        return self._clock_action("reset")

    def fast_forward(self, count=24) -> dict:
        return self._clock_action("fast_forward", count=int(safe_float(count, 24)))

    def sentiment(self) -> dict:
        """交易所全站市场情绪：涨跌家数 / 多空持仓比 / 恐慌贪婪指数（真实数据）。"""
        resp = self.client.get("/api/market/sentiment")
        info = resp.get("sentiment") if isinstance(resp, dict) else None
        return dict(info) if isinstance(info, dict) else dict(resp)

    # ------------------------------------------------------------ 健康
    def health(self) -> dict:
        try:
            info = self.client.get("/api/health", auth=False)
            return {
                "ok": True,
                "name": self.name,
                "label": self.label,
                "version": info.get("version", ""),
                "base_url": self.client.base_url,
                "detail": f"已连接 {self.client.base_url}，{len(self._symbols)} 个交易对",
            }
        except HttpError as exc:
            return {"ok": False, "name": self.name, "label": self.label,
                    "base_url": self.client.base_url, "error": exc.message}
