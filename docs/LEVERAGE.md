# 加杠杆（保证金交易）· 实现方案与接入说明

> 一句话：给账户加一个「杠杆倍数」（1x ~ 100x，默认 1x 完全等于原来的行为）。
> 杠杆只放大**最多能开多大仓位**，不会凭空增加权益；借来的钱按日计息，
> 卖出/撤单自动还款，权益跌破维持保证金线会被强制平仓。
>
> 两个系统口径完全一致：**总资产（权益）= 可用现金 + 挂单冻结 + 持仓市值 − 负债**。

---

## 一、功能范围（做了什么）

| 场景 | 杠杆怎么生效 |
|------|--------------|
| **SimMarket 交易端**（手动下单） | 账户卡片里选 1x/2x/3x/5x/10x/20x/50x/100x → 应用；买入按 `名义/杠杆 + 手续费` 校验保证金，现金不够自动借入 |
| **SimMarket 控制台**（`/admin`） | 「用户与资金」新增 `杠杆 / 负债` 列，鼠标悬停可看累计利息 |
| **QuantCore 历史回测** | 侧栏选杠杆 → 回测按杠杆放大仓位上限、按 K 线虚拟时间计息、跌破维持保证金线强平 |
| **QuantCore 纸面通道**（`broker.type = paper`） | 本地组合账本同样借款/计息/强平 |
| **QuantCore 接币交所**（`broker.type = simmarket`） | 启动会话前自动把杠杆同步到交易所账户；账户/负债以交易所为准对账 |

**1x 时与原版本逐字节等价**：不借款、不计息、不强平，所有旧测试原样通过。

---

## 二、核心逻辑与公式

### 1. 权益（总资产）恒等式

```
权益 = 可用现金 + 挂单冻结 + 持仓净市值（多头为正、空头为负） − 负债
总敞口 = Σ|持仓数量| × 最新价（多头市值 + 空头市值）
保证金率(%) = 权益 / 总敞口 × 100
```

> 支持做多做空后，保证金率与强平线都按**总敞口**（多空绝对值之和）计算；
> 空头的开仓、平仓、强平规则见 [`docs/LONG_SHORT.md`](LONG_SHORT.md)。

两边（QuantCore `Portfolio`、SimMarket `trading_service.get_account`）都用这个口径，
所以量化平台、交易端、控制台三处显示的数字一致（同一行情 tick 内逐字段相等）。

### 2. 买入与借款（只借「不够的部分」）

设买入名义金额 `N = 价格 × 数量`，手续费 `F`，杠杆 `L`：

```
自有保证金下限 = N / L + F
若 可用现金 < N / L + F  → 拒绝（可用保证金不足）
若 可用现金 < N + F      → 借入差额 borrow = N + F − 可用现金，计入负债 debt
```

- 3x 杠杆、现金 1 万：最多可开约 3 万名义仓位（满仓时自有资金 1 万 + 借款 2 万）。
- 如果只买 5 千名义，现金够付，就**不会借钱**（不产生利息）。
- 手续费必须用自有资金覆盖，不能借来交手续费。

### 3. 自动还款

以下时机把可用现金优先拿去还债（现金↓、负债↓同额，**不改变权益**，只减少后续利息）：

- 卖出回款
- 撤单 / 未成交部分释放的冻结资金
- 成交时因成交价更优而退回的找零

### 4. 利息（按虚拟时间，复利）

```
利息 = 负债 × 日利率 × 经过秒数 / 86400
利息计入负债（复利），同时记入累计利息 total_interest
```

- 默认日利率 **0.05%/天**（年化约 18.25%），可在配置里改。
- 用的是**虚拟市场时间**：调试台加速 / 快进 / 步进时，利息按虚拟时间走，不会「时间飞了利息没动」。
- 时钟被拨回（调试台「回到实时」）只重置计息基准，**不倒扣利息**。

### 5. 强制平仓（维持保证金）

```
触发条件：负债 > 0 且 权益 < 持仓市值 × 维持保证金率（默认 0.5%）
```

> **为什么默认维持保证金率是 0.5%，不是 5%？**
> 100 倍满仓时初始保证金率只有 `1/100 = 1%`；如果维持线是 5%，开仓瞬间就低于强平线。
> 所以默认维持线设为 0.5%，让初始保证金率正好是维持线的 2 倍。
> 同时加了保护：**有效杠杆上限 = min(配置 max, 1 ÷ (2 × 维持保证金率))**。
> 默认 0.5% → 最高 100 倍；如果把维持线调回 5%，上限会自动收紧到 10 倍。

触发后：

1. 撤掉该账户全部挂单，释放冻结现金 / 冻结持仓
2. 按最新价市价卖出全部持仓（taker 费率），写委托 / 成交 / 已实现盈亏
3. 回款自动还债；极端跳空导致资不抵债的剩余负债留在账上（真实交易所的穿仓处理）
4. 写 `cash_flows(type=liquidation)` 与 `audit_logs(action=强制平仓)`

参考（默认维持线 0.5%）：3 倍满仓约在价格下跌 ~33% 时强平，5 倍约 19%，
10 倍约 9.5%，100 倍约 0.5%。**100 倍下价格反向波动 0.5% 就接近强平，风险极高。**
**杠杆越高，越容易被强平；亏损和收益同样放大。**

### 6. 风控与杠杆的关系（QuantCore）

杠杆只放大「可用购买力」和名义仓位上限，**风控比例本身不变**：

```
单币名义上限 = 总资产 × max_position_pct × 杠杆
单笔名义上限 = 总资产 × max_order_pct × 杠杆
可用购买力   = (可用现金 − 总资产 × min_cash_pct) × 杠杆
```

- 止损、止盈、移动止损、当日亏损熔断仍按权益比例判断；
- 现金底线（默认 5%）仍然保留，不会把最后一分钱都借出去；
- 回测 / 纸面盘同样执行「权益/持仓市值 < 维持保证金率（默认 0.5%）时强平」并当日停止开新仓。

---

## 三、配置项

### 1. QuantCore（`QuantCore/config.json`，缺省自动补默认值）

```json
"leverage": {
  "default": 1.0,               // 默认杠杆倍数（1 = 不加杠杆）
  "max": 100.0,                 // 允许的最大杠杆倍数（默认最高 100 倍，前端超出的档位自动隐藏）
  "borrow_rate_daily": 0.0005,  // 借款日利率：0.05%/天，年化约 18.25%
  "maintenance_ratio": 0.005    // 维持保证金率 0.5%：低于该值强制平仓；调高会自动收紧有效 max
}
```

`config.example.json` 与 `config.simmarket.json` 已同步加入该段；
老配置文件不需要手动改，`config.load()` 会深度合并默认值。

### 2. SimMarket（`SimMarket/backend/config.py` 常量）

| 常量 | 默认值 | 含义 |
|------|--------|------|
| `DEFAULT_LEVERAGE` | `1.0` | 开户默认杠杆（1x） |
| `MAX_LEVERAGE` | `100.0` | 最大杠杆倍数（实际生效值受维持保证金率约束） |
| `BORROW_RATE_DAILY` | `0.0005` | 借款日利率（0.05%/天） |
| `MAINTENANCE_MARGIN_RATIO` | `0.005` | 维持保证金率（0.5%，对应最高 100 倍） |
| `effective_max_leverage()` | `min(MAX_LEVERAGE, 1 ÷ (2 × 维持保证金率))` | 有效杠杆上限；调高维持线会自动收紧，避免开仓即强平 |

---

## 四、接入方式（怎么用）

### 1. 界面上

- **量化平台**（`http://127.0.0.1:8910`）：左侧「杠杆倍数」选 1x/2x/3x/5x/10x/20x/50x/100x，
  再点「开始运行 / 开始回测」。运行中不能改杠杆（杠杆在启动时同步给交易所）。
  总资产旁会出现「杠杆 3x」徽标，可用现金下方显示 `负债 xxx · 保证金率 xx%`。
- **交易端**（`http://127.0.0.1:8810`）：左侧「账户」卡片 →「调整杠杆」下拉选倍数 → 应用。
  账户卡片同步显示 杠杆 / 负债 / 保证金率 / 累计利息；买入的 25%~100% 快捷比例
  按「可用现金 × 杠杆」计算。降杠杆时若当前持仓保证金超过新杠杆上限会被拒绝（先减仓/还款）。
- **控制台**（`http://127.0.0.1:8810/admin`）：「用户与资金」新增「杠杆 / 负债」列。

### 2. HTTP 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `http://127.0.0.1:8810/api/account/leverage` | 设置账户杠杆 `{ "leverage": 3 }`（需登录 token） |
| GET | `http://127.0.0.1:8810/api/account` | 新增返回 `leverage / debt / total_interest / margin_ratio / buying_power / max_leverage / borrow_rate_daily / maintenance_ratio` |
| POST | `http://127.0.0.1:8910/api/session/start` | 新增参数 `"leverage": 3`（接币交所时会先调交易所接口同步） |
| POST | `http://127.0.0.1:8910/api/backtest` | 新增参数 `"leverage": 3`，结果多返回 `leverage / liquidations` |
| GET | `http://127.0.0.1:8910/api/config`、`/api/state` | 新增 `leverage` / `leverage_config` 配置段 |

示例（手动验证）：

```bash
# 交易端把 demo 账户调到 3 倍
curl -X POST http://127.0.0.1:8810/api/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"demo\",\"password\":\"demo123456\"}"
# 取返回的 token 后：
curl -X POST http://127.0.0.1:8810/api/account/leverage \
  -H "Content-Type: application/json" -H "Authorization: Bearer <token>" \
  -d "{\"leverage\":3}"

# 量化平台用 3 倍杠杆跑回测
curl -X POST http://127.0.0.1:8910/api/backtest \
  -H "Content-Type: application/json" \
  -d "{\"strategy\":\"ma_cross\",\"capital\":100000,\"days\":2000,\"leverage\":3}"
```

### 3. 接币交所时的账户归属

接 SimMarket 时，**账户以交易所为准**：

1. `App.start_session` 校验杠杆 → 调 `SimMarketBroker.set_leverage()` → `POST /api/account/leverage`
2. 交易所把 `leverage` 记在账户上，之后该账户所有买单都按这个杠杆校验保证金
3. 引擎每轮 `sync_account()` 把交易所的 `leverage / debt / total_interest / margin_ratio` 拉回本地，
   `risk.plan_buy` 用同步后的杠杆计算购买力；强平由交易所负责，引擎不重复强平

---

## 五、改动的模块清单

### SimMarket（模拟币交所）

| 文件 | 改动 |
|------|------|
| `backend/config.py` | 新增 `DEFAULT_LEVERAGE / MAX_LEVERAGE(100) / BORROW_RATE_DAILY / MAINTENANCE_MARGIN_RATIO(0.5%)` 与 `effective_max_leverage()` 保护 |
| `backend/schema.sql` | `accounts` 新增 `leverage / debt / total_interest / last_interest_ts`；`asset_snapshots` 新增 `debt`；`cash_flows.type` 扩展 `borrow / repay / liquidation` |
| `backend/db.py` | `init_db()` 增加 `_ensure_columns()`：按 `PRAGMA table_info` 给已有老库幂等 `ALTER TABLE` 补列（用户现有 `simmarket.db` 直接可用） |
| `backend/services/trading_service.py` | `get_account` 输出杠杆字段并按分取整；`place_order` 保证金校验 + 自动借入；`_settle_fill` / `_release_all` 自动还款；新增 `_repay_debt / set_leverage / accrue_interest / check_liquidations / _liquidate`；`settle` 快照带负债 |
| `backend/services/admin_service.py` | `list_users` 带 `leverage / debt / total_interest`；`reset_user` 重置杠杆与负债 |
| `backend/services/debug_service.py` | 资产快照返回 `debt` |
| `backend/server.py` | 行情线程每 tick：计息 → 撮合挂单 → 强平检查 → 结算 |
| `backend/market.py` | `fast_forward` 同步接入计息与强平 |
| `backend/api/routes.py` | 新增 `POST /api/account/leverage` |
| `frontend/index.html` / `app.js` / `style.css` | 账户卡片杠杆/负债/保证金率/累计利息 + 杠杆调整控件；买入快捷比例按杠杆算；下单提示显示可买额度 |
| `frontend/admin.html` / `admin.js` / `admin.css` | 用户与资金表新增「杠杆 / 负债」列 |
| `tests/test_leverage.py`（新增） | 15 个用例：默认 1x、设置边界、借款买入、保证金拦截、撤单还款、卖出还款、虚拟时间计息、降杠杆保护、强平、快照负债、控制台字段、老库迁移、100 倍杠杆、维持线收紧上限 |

### QuantCore（量化平台）

| 文件 | 改动 |
|------|------|
| `quantcore/config.py` | 新增 `leverage` 默认配置段（max 100 / 维持线 0.5%）与 `leverage_conf()` 边界兜底（含维持线收紧上限） |
| `quantcore/core/portfolio.py` | `leverage / debt / total_interest`；`total_asset` 扣负债；`buy` 保证金校验与自动借入；`sell` 自动还款；`accrue_interest / margin_ratio / is_liquidatable`；`apply_account / to_state / from_state / snapshot` 保留杠杆字段 |
| `quantcore/engine/risk.py` | `plan_buy` 按杠杆放大购买力与名义仓位上限（风控比例不变） |
| `quantcore/engine/backtest.py` | 按 K 线虚拟时间计息；跌破维持保证金线强平；结果返回 `leverage / liquidations` |
| `quantcore/engine/live.py` | 纸面通道按虚拟时间计息 + 强平；接交易所时同步杠杆/负债；`state` 带 `leverage_config`；恢复存档保留杠杆 |
| `quantcore/brokers/simmarket_broker.py` | 新增 `set_leverage()` |
| `quantcore/api/app.py` | `start_session / run_backtest` 校验并接入 `leverage`；接币交所前同步杠杆；`config_view / state` 暴露杠杆配置 |
| `frontend/index.html` / `app.js` / `style.css` | 侧栏杠杆选择器、KPI 杠杆徽标/负债/保证金率、请求携带 `leverage`、回测结果展示杠杆与强平次数 |
| `config.example.json` / `config.simmarket.json` | 增加 `leverage` 配置段 |
| `tests/test_leverage.py`（新增） | 18 个用例：组合借款/还款/计息/强平、风控购买力、回测杠杆与强平、接口校验、纸面会话杠杆下单、交易所杠杆字段同步、100 倍默认与维持线收紧上限 |

### 文档

- `docs/LEVERAGE.md`（本文件）
- `README.md` / `QuantCore/README.md` / `SimMarket/README.md` 补充杠杆说明

---

## 六、验证结果

- SimMarket：**80 个测试全部通过**（含杠杆 15 个、做空 8 个、时间波动回归 8 个、情绪 5 个及既有回归用例）
- QuantCore：**107 个测试全部通过**（含杠杆 18 个、做空 14 个、情绪 6 个及既有回归用例）；`python run.py --check` 全绿
- 端到端（临时副本、隔离端口 8821/8911、暂停行情后逐字段比对）：
  - 量化平台以 3x 杠杆手动市价买入 2 BTC（约 19.2 万名义 > 10 万现金）
  - 交易所接受并部分成交（盘口深度限制），产生负债 84,932.15 USDT
  - 量化平台 / 交易端账户：`cash 0.00 · frozen 0.00 · market_value 184,644.88 ·
    total_asset 99,712.73 · debt 84,932.15 · leverage 3.0 · margin_ratio 54.0 · total_fee 147.8275`
    **逐字段完全相等**
  - 控制台「用户与资金」复用同一 `get_account()`，数字同源

---

## 七、边界与风险提示

- **杠杆放大亏损**：3x 下标的跌 10%，权益约跌 30%；跌到维持保证金线会被强平。
  100x 下价格反向波动约 0.5% 就会强平，属于极高风险档位，建议先用 2x~3x 熟悉规则。
- **强平是市价成交**：按最新价并扣 taker 手续费；极端跳空可能穿仓（剩余负债保留）。
- **利息按虚拟时间计**：调试台加速时间会同时加速利息累积，这是刻意设计（与行情同一时间轴）。
- **降杠杆有限制**：有负债时降到过低会被拒绝，需先减仓或还款。
- **1x 默认完全兼容**：不改配置、不选杠杆时，行为和升级前一致。
- 本系统是学习与验证工具，不是投资建议；模拟盘能加杠杆不代表真实市场能借到钱或能成交。
