# 对接说明

这套系统从设计上把三件事拆成了三个可替换的部件：

```
行情来源（可换）  →  策略  →  风控  →  交易通道（可换）
     ①               ③                   ②
```

换任何一块，其余部分都不用改。本文说明每个对接点的契约、HTTP 接口清单，
以及状态字段的含义。

---

## 一、对接点 ①：行情数据源

文件：`quantcore/data/base.py`

```python
class DataSource(ABC):
    name: str          # 标识，如 "mock"
    label: str         # 中文说明，前端会显示

    def connect(self) -> None: ...
    def close(self) -> None: ...

    @abstractmethod
    def list_symbols(self) -> list[dict]: ...
    # [{"symbol": "BTC/USDT", "name": "比特币", "base": "BTC",
    #   "quote": "USDT", "sector": "主流币"}]

    @abstractmethod
    def get_quotes(self, symbols: list[str] | None) -> dict[str, Quote]: ...

    @abstractmethod
    def get_bars(self, symbol: str, limit: int = 500) -> list[Bar]: ...

    def is_live(self) -> bool: ...
    def clock(self, force: bool = False) -> dict: ...   # 可选：交易所时间
```

### 约定

- 价格单位是计价货币（一般 USDT），币量是币，时间戳是 Unix 秒
- `get_bars()` 必须按时间升序，最后一根是「当前/最新」
- 取不到的标的**不要抛异常**，直接从结果里省略即可
- `clock()` 是可选能力：实现了，引擎的跨日/熔断/净值时间轴就跟着交易所走；
  没实现（`raise NotImplementedError`），自动退回本机时间

### 新增一个数据源

```python
# quantcore/data/binance_source.py
class BinanceSource(DataSource):
    name = "binance"
    label = "币安现货"
    ...
```

然后在 `quantcore/data/__init__.py` 的 `build_source()` 里加一个分支：

```python
if kind == "binance":
    return BinanceSource(conf.get("binance", {}))
```

最后把 `config.json` 的 `data.source` 改成 `binance`。

---

## 二、对接点 ②：交易通道

文件：`quantcore/brokers/base.py`

```python
class BrokerAdapter(ABC):
    name: str
    label: str
    external: bool     # True 时前端会显示「外部通道」提示

    def connect(self) -> None: ...

    @abstractmethod
    def get_account(self) -> dict: ...        # {"cash": float, "total_asset": float}
    @abstractmethod
    def get_positions(self) -> list[dict]: ...# [{"symbol","qty","avg_cost"}]

    @abstractmethod
    def place_order(self, symbol, side, qty, price=None,
                    order_type="limit") -> dict: ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> dict: ...
    @abstractmethod
    def list_orders(self, limit: int = 50) -> list[dict]: ...

    def sync_market(self, quotes: dict) -> None: ...   # 纸面通道用它推进挂单
    def estimate_fee(self, price, qty, side, liquidity="taker") -> float: ...
```

### 下单回执格式（重要）

```python
{
    "ok": True,
    "broker_order_id": "PB000001",
    "status": "filled",          # filled / partial / submitted / cancelled / rejected
    "filled_qty": 0.05,          # 累计成交量
    "filled_amount": 4800.0,     # 累计成交金额（价格×数量）
    "price": 96000.0,            # 累计成交均价
    "fee": 3.84,                 # 累计手续费
    "reason": "",                # 未完全成交的原因，前端会显示
}
```

**必须是累计值，不是增量。** 引擎按 `filled_qty - order.booked_qty` 计算增量入账，
用增量会重复记账。

### 为什么不在这里记账

通道只管「把单送出去、把回执拿回来」。账本由引擎维护，
这样回测、本地撮合、远程交易所三套账的算法完全一致，
也能顺便验证「通道侧成交」和「本地账本」对不对得上。

---

## 三、对接点 ③：策略

文件：`quantcore/strategies/base.py`

```python
class Strategy(ABC):
    key: str                 # 唯一标识
    name: str                # 显示名
    tagline: str             # 一句话说明
    description: str         # 详细说明（支持 \n）
    params_schema: list[dict]# 前端据此自动生成滑块

    @property
    def warmup(self) -> int: ...   # 需要多少根 K 线预热

    @abstractmethod
    def evaluate(self, symbol, bars, position, index=-1) -> Signal | None: ...
    def inspect(self, symbol, bars, position, index=-1) -> dict: ...
```

### 参数定义

```python
params_schema = [
    {"key": "fast", "label": "快线周期", "type": "int", "default": 12,
     "min": 2, "max": 120, "step": 1, "help": "越小越灵敏，信号越多"},
]
```

前端会根据 `type` 决定用整数还是小数，`help` 会显示在滑块下方。

### 信号

```python
Signal(
    symbol="BTC/USDT",
    action="buy",        # buy / sell
    score=72.5,          # 0~100，全自动模式按它排序选币
    reason="金叉：MA12 上穿 MA48，间距 0.42%",
    strategy="ma_cross",
    price=96000.0,
)
```

`reason` 会原样显示给用户，**请写人话**。

### 铁律：不能用未来数据

`evaluate(index=i)` 只能读 `bars[0..i]`。用 `bars[i+1]` 就是未来函数，
回测会漂亮得离谱，实盘一分钱都赚不到。

回测引擎的约定是「第 i 根收盘出信号，第 i+1 根开盘成交」，
`tests/test_backtest.py::test_no_lookahead` 专门验证这一点。

---

## 四、规则化自定义策略

不想写 Python 的用户，可以在界面上用「指标 + 比较符 + 且/或」拼策略。
它存成 JSON，由 `quantcore/strategies/rule_engine.py` 解释执行。

```json
{
  "name": "RSI 超卖抄底",
  "tagline": "RSI 上穿 30 且站上 120 均线",
  "entry": {
    "logic": "and",
    "rules": [
      {"left": {"kind": "indicator", "name": "rsi", "params": {"period": 14}},
       "op": "cross_up",
       "right": {"kind": "value", "value": 30}},
      {"left": {"kind": "indicator", "name": "price", "params": {}},
       "op": ">",
       "right": {"kind": "indicator", "name": "ma", "params": {"period": 120}}}
    ]
  },
  "exit": {
    "logic": "or",
    "rules": [
      {"left": {"kind": "indicator", "name": "rsi", "params": {"period": 14}},
       "op": ">",
       "right": {"kind": "value", "value": 70}}
    ]
  }
}
```

可用指标：`price` `ma` `ema` `rsi` `atr` `highest` `lowest` `change`
`macd_hist` `bb_upper` `bb_lower`

可用比较符：`>` `<` `>=` `<=` `cross_up` `cross_down`

参数会被校验并夹到合法范围内（比如 RSI 周期最大 60），
非法定义会返回 400 和一句人话错误。

存储位置：`data/custom_strategies.json`（首次运行会从
`data/custom_strategies.example.json` 复制两个示例过来）。

---

## 五、HTTP 接口清单

所有接口都返回 JSON，成功时 `{"ok": true, ...}`，
失败时 `{"ok": false, "error": {"code": "...", "message": "人话"}}`。

### 元信息

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/health` | 版本、行情源状态、引擎是否在跑 |
| GET | `/api/config` | 配置（密码已打码） |
| GET | `/api/strategies` | 策略清单（含参数定义） |
| GET | `/api/strategies/catalog` | 自定义策略的指标/比较符目录 |
| GET | `/api/universe` | 全部交易对 + 最新报价 |

### 运行控制

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/state` | 完整运行状态（下面单独说明） |
| POST | `/api/session/start` | 启动模拟盘，body: `{mode, strategy, params, symbols, capital}` |
| POST | `/api/session/stop` | 停止 |
| POST | `/api/session/pause` | 暂停（止损止盈仍然生效） |
| POST | `/api/session/resume` | 恢复 |

### 委托

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/orders/confirm` | 确认半自动待确认单，body: `{order_id}` |
| POST | `/api/orders/reject` | 忽略待确认单 |
| POST | `/api/orders/cancel` | 撤掉通道侧挂单 |
| POST | `/api/orders/place` | 手动下单验证撮合，body: `{symbol, side, type, price, qty}` |

### 回测与行情

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/backtest` | 跑一次回测，body: `{strategy, params, symbols, capital, days}` |
| GET | `/api/backtest/latest` | 最近一次回测结果 |
| GET | `/api/klines?symbol=&limit=` | K 线（画图用） |
| GET | `/api/depth?symbol=` | 合成订单簿快照 |

### 自定义策略

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/strategies/custom` | 我的策略列表 |
| POST | `/api/strategies/custom/create` | 新建 |
| POST | `/api/strategies/custom/update` | 更新，body 需带 `key` |
| POST | `/api/strategies/custom/delete` | 删除，body: `{key}` |

### 交易所时间

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/market/clock` | 虚拟时间、加速档位、是否管理员 |
| POST | `/api/market/clock` | 控制，body: `{action, minutes}`；需管理员 |

### 切换行情源

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/source` | body: `{source: "mock" / "simmarket" / "csv"}` |

---

## 六、`/api/state` 字段说明

这是前端每秒轮询的主接口，字段固定。

```jsonc
{
  "running": true,            // 是否在跑
  "paused": false,
  "mode": "auto",             // auto / semi
  "strategy": { ... },        // 策略 describe() 结果
  "symbols": ["BTC/USDT"],    // 监控范围

  "account": {                // 账户快照（Portfolio.snapshot()）
    "cash": 5043.83, "market_value": 95612.47, "total_asset": 100656.30,
    "total_pnl": 656.30, "total_pnl_pct": 0.66,
    "realized_pnl": 120.5, "total_fee": 75.9,
    "position_count": 4, "fill_count": 4,
    "positions": [ { "symbol": "...", "qty": 0.01, "avg_cost": 96000.0,
                     "last": 97000.0, "market_value": 970.0,
                     "pnl": 10.0, "pnl_pct": 1.04 } ]
  },

  "quotes": [ { "symbol": "BTC/USDT", "last": 97000.0, "bid": 96995.0,
                "ask": 97005.0, "change_pct": 1.2, "held": false } ],

  "pending": [ ... ],         // 半自动待确认单
  "open_orders": [ ... ],     // 已报未成交
  "orders": [ ... ],          // 已结束委托（最近 60 条）
  "trade_log": [ ... ],       // 成交明细（最近 120 条）

  "equity": [ { "ts": 1797170000, "total": 100656.3,
                "cash": 5043.8, "market_value": 95612.5 } ],

  "scan": [ { "symbol": "BTC/USDT", "state": "多头排列",
              "detail": "快线在慢线上方 0.42%，持仓中，等死叉卖出",
              "tags": ["MA12 97010.2", "MA48 96550.1"] } ],

  "performance": { ... },     // 实时绩效（与回测同一套算法）
  "risk": { ... },            // 风控参数（百分比已换算）
  "market_clock": { ... },    // 交易所时间状态
  "logs": [ ... ],            // 运行日志
  "trading_day": "2026-12-13",
  "day_pnl": -500.94, "day_pnl_pct": -0.5,
  "halted_today": false
}
```

---

## 七、SimMarket 协议（本项目实现的那套）

QuantCrypto 作为客户端时，只依赖下面这几个接口：

| 方法 | 路径 | 用途 |
|------|------|------|
| POST | `/api/auth/login` | `{username, password}` → `{token, user}` |
| POST | `/api/auth/register` | 同上（账号不存在时自动开户） |
| GET | `/api/health` | 版本与状态 |
| GET | `/api/market/symbols` | 交易对列表 |
| GET | `/api/market/quotes?symbols=a,b` | 报价（含 bid/ask） |
| GET | `/api/market/klines?symbol=&limit=` | K 线 |
| GET | `/api/market/clock` | 交易所时间（带 token 时会返回 `admin` 标记） |
| POST | `/api/market/clock` | 时间加速（需管理员） |
| GET | `/api/account` | 账户与持仓 |
| POST | `/api/orders` | `{symbol, side, type, price, qty}` |
| POST | `/api/orders/cancel` | `{id}` |
| GET | `/api/orders?limit=` | 委托列表（对账用） |

鉴权用 `Authorization: Bearer <token>`。
token 是交易所自己签的 HMAC 串，7 天有效。

> 注意：`symbol` 里带斜杠（`BTC/USDT`），放在 **query 参数**里传，
> 不要拼进路径，否则会被当成两级路径。

---

## 八、自己写程序驱动这套系统

最省事的办法是调 HTTP 接口：

```python
import json, urllib.request

def post(path, payload):
    req = urllib.request.Request(
        "http://127.0.0.1:8910" + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req).read())

# 跑一次回测
result = post("/api/backtest", {"strategy": "ma_cross", "capital": 100000, "days": 1500})
print(result["metrics"]["total_return"])

# 启动半自动，只盯两个币
post("/api/session/start", {"mode": "semi", "strategy": "breakout",
                            "symbols": ["BTC/USDT", "ETH/USDT"]})
```

也可以直接在 Python 里 `from quantcore.api.app import App`，
拿到的对象和 HTTP 层用的是同一个，方法一一对应。
