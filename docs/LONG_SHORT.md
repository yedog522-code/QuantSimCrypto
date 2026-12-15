# 做多做空（双向持仓）· 实现说明

> 一句话：交易不再只能「先买后卖」。现在可以做多（买涨）也可以做空（买跌），
> 平仓方式分别是「卖出平多」和「买入平空」。SimMarket 与 QuantCore 共用同一套口径。

---

## 一、四种操作

| 方向 | 操作 | 含义 | 下单参数（SimMarket / QuantCore 手动单） |
|------|------|------|------------------------------------------|
| 做多 | 买入 | 开多 / 加多 | `direction=long, side=buy` |
| 做多 | 卖出 | 平多 / 减多 | `direction=long, side=sell` |
| 做空 | 卖出 | 开空 / 加空（卖出借来的币） | `direction=short, side=sell` |
| 做空 | 买入 | 平空 / 减空（买回还币） | `direction=short, side=buy` |

- **多空互斥**：同一交易对同时只持有一个方向。持多时不能直接开空，需先平多；
  持空时不能直接开多，需先平空。
- **不传 `direction` 时**按现有持仓推断（无持仓默认 `long`），旧接口与旧调用完全兼容。

## 二、持仓与账本口径

持仓 `qty` 改为**带符号**：

```
qty > 0  多头（做多）
qty < 0  空头（做空）
```

| 指标 | 公式 |
|------|------|
| 多头市值 | Σ `max(qty, 0) × 最新价` |
| 空头市值 | Σ `|min(qty, 0)| × 最新价` |
| 持仓净市值 | 多头市值 − 空头市值（空头为负） |
| 总敞口（gross） | 多头市值 + 空头市值 = Σ`|qty| × 最新价` |
| 权益（总资产） | 可用现金 + 挂单冻结 + 持仓净市值 − 负债 |
| 保证金率 | 权益 / 总敞口 × 100 |
| 多头盈亏 | (最新价 − 成本价) × 数量 |
| 空头盈亏 | (成本价 − 最新价) × 数量 |

开空时卖出借来的币，回款进入可用现金（不产生 USDT 负债 `debt`）；
平空时用现金买回，按 `(开空均价 − 买回价) × 数量 − 手续费` 结算已实现盈亏。
**强平触发线改为 `权益 < 总敞口 × 维持保证金率`**，多空都适用。

## 三、保证金与冻结

| 操作 | 冻结 | 保证金校验 |
|------|------|------------|
| 开多 / 加多 | 冻结全额（自有现金不足时差额自动借入，计入负债） | 可用保证金 ≥ 名义/杠杆 + 手续费 |
| 平多 / 减多 | 冻结要卖出的多头币量 | 可用多头持仓 ≥ 卖出量 |
| 开空 / 加空 | 不冻结现金（挂单占用计入「未成交开仓名义」） | 可用保证金 ≥ 名义/杠杆 + 手续费 |
| 平空 / 减空 | 冻结买回所需现金 + 要平掉的空头持仓 | 可用空头持仓 ≥ 买回量，且可用现金足够 |

`可用保证金 = 权益 − (总敞口 + 未成交开仓单名义) / 杠杆`。
平空买单若成交价优于挂单价，多冻结部分退回；撤单释放冻结（现金与持仓）并自动还负债。

**挂单冻结与孤儿单处理（2026-12-15 修复）**
- 平空挂单与平多一样冻结持仓：同一空头不能同时挂出多张合计超量的平仓单
  （否则一张成交后，其余挂单就成了「无仓可平」的孤儿单）。
- `tick_orders` 遇到「持仓已不存在 / 数量不足」的平仓挂单（含旧版本遗留的孤儿单）时，
  自动撤单并释放冻结（`reject_reason` 写明原因），不再抛异常回滚；行情线程不会因此
  每个 tick 报错 `空头持仓记录丢失，无法平空`，也不会连累后面的强平与结算检查。
- QuantCore `LiveEngine` 下单前先撤掉同币种、同买卖侧、同方向的旧挂单（新意图取代旧意图），
  避免新平仓单/止损单被旧挂单冻结的持仓挡住。

## 四、强平（多空通用）

1. 撤掉该账户全部挂单，释放冻结现金与冻结持仓
2. 逐个持仓平仓：**多头市价卖出**，**空头市价买回**（taker 费率），写委托 / 成交 / 盈亏
3. 回款先还负债；若资不抵债（跳空穿仓），差额转为负债保留在账上
4. 写 `cash_flows(type=liquidation)` 与 `audit_logs(action=强制平仓)`

## 五、QuantCore 策略与引擎

- **策略信号**：`buy` 开多、`sell` 平多、`short` 开空、`cover` 平空。
- **内置策略**（双均线 / RSI 均值回归 / 通道突破）新增参数 `allow_short`（开关，默认关）：
  - 开启后：空仓遇到看空信号 → 开空；持空遇到看多信号 → 平空；
  - 关闭时行为与原来完全一致（只做多）。
  - 自定义规则策略仍为只做多。
- **风控**：新增 `plan_short` / `plan_cover`；`check_stops` 同时检查多头与空头
  （空头止损/止盈方向相反，移动止损跟踪「最低价」的反弹幅度）。
- **回测**：支持 short/cover 成交、空头盘中止损止盈、空头维持保证金强平。
- **实盘 / 纸面盘**：`LiveEngine` 订单带 `direction`；纸面通道直接记本地账本，
  接币交所时把 `direction` 发给交易所并按交易所账户对账。
- **前端**：右侧手动下单新增「做多 / 做空」切换（开多/平多/开空/平空按钮文案），
  持仓表新增「方向」列；策略参数支持开关控件（「允许做空」）。

## 六、改动模块清单

### SimMarket
| 文件 | 改动 |
|------|------|
| `backend/schema.sql` | `orders.direction`（默认 long）；`positions.qty` 带符号说明 |
| `backend/db.py` | 迁移补列新增 `orders.direction`；`_ensure_columns` 跳过不存在的表 |
| `backend/services/trading_service.py` | 下单支持 direction；`_settle_fill` 四种组合结算；`_release_all` 区分方向；新增 `_account_metrics`（多空权益/总敞口/可用保证金）；`get_account` 输出多空市值与方向；强平覆盖多空；结算快照按带符号持仓统计 |
| `backend/services/admin_service.py` | 复用 `get_account`，控制台自动显示多空口径 |
| `frontend/index.html` / `app.js` / `style.css` | 做多/做空切换、持仓方向列、多头/空头市值、开多/平多/开空/平空文案 |
| `tests/test_short.py`（新增） | 8 个用例：开空、杠杆做空保证金、多空冲突、平空盈利、限价开空撤单、空头强平、委托成交方向、老库补列 |

### QuantCore
| 文件 | 改动 |
|------|------|
| `quantcore/core/models.py` | `Position` 带符号 qty、direction/abs_qty、多空通用市值与盈亏；`Order.direction` |
| `quantcore/core/portfolio.py` | `buy/sell` 多空互斥；新增 `open_short/cover`；`gross_value/available_margin`；`margin_ratio/is_liquidatable` 按总敞口；对账/存档/快照保留空头与极值 |
| `quantcore/engine/risk.py` | `plan_short/plan_cover`；`check_stops` 多空双向（含空头移动止损） |
| `quantcore/engine/backtest.py` | short/cover 成交与记录、空头止损止盈、空头强平 |
| `quantcore/engine/live.py` | 订单方向、四种成交入账、扫描/止损/强平多空适配、手动下单 direction |
| `quantcore/strategies/ma_cross.py` `rsi_reversion.py` `breakout.py` | 新增 `allow_short` 参数与 `short/cover` 信号 |
| `quantcore/brokers/base.py` `paper_broker.py` `simmarket_broker.py` | `place_order(..., direction=)`；委托列表带方向 |
| `frontend/index.html` `app.js` `style.css` | 手动下单方向切换、持仓方向列、开平仓文案、策略参数开关控件 |
| `tests/test_short.py`（新增） | 14 个用例：组合空头盈亏/保证金/互斥/存档/强平、风控做空与空头止损移动止损、回测做空与止损、策略做空信号、纸面实盘做空平空、交易所空头同步 |

### 其他
- 每个页面的标签页图标（favicon）：`QuantCore/frontend/favicon.svg`、
  `SimMarket/frontend/favicon.svg`、`SimMarket/frontend/admin-favicon.svg`，
  三个 HTML 头部加 `link rel="icon"`。

## 七、验证结果

- SimMarket：**80 个测试全部通过**（含做空 8 个、时间波动回归 8 个、情绪 5 个及既有回归用例）
- QuantCore：**101 个测试全部通过**（含做空 14 个及既有回归用例）；`run.py --check` 全绿
- 端到端（临时副本、隔离端口、暂停行情逐字段比对）：
  - 量化平台以 3x 杠杆手动做空 1 BTC → 交易所成交 1.0 BTC，持仓 `qty = -1.0`、方向 short，
    量化平台与交易所账户 `total_asset 99,885.96 / cash 195,882.64 / market_value -95,996.68 /
    short_value 95,996.68 / debt 0 / margin_ratio 104.05` **逐字段完全相等**
  - 随后买入平空 1.0 BTC 成交，持仓归零，账户继续与交易所一致
- 三个页面 favicon 均返回 `200 image/svg+xml`，HTML 中带 `rel="icon"` 链接

## 八、注意

- 做空是「卖出借来的币」，价格上涨会亏损，极端上涨可能被强平甚至穿仓。
- 模拟盘不收取币种借币费（只对杠杆做多的 USDT 借款计息）。
- 多空互斥是刻意设计：想反手请先平仓，再开反向仓。
- 本系统是学习与验证工具，不是投资建议。
