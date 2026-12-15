# 市场情绪面板 · 实现说明

> 三项指标全部由**真实行情与真实持仓**实时计算，没有任何随机数或写死的示例值：
>
> 1. **涨跌家数**：16 个交易对里上涨 / 下跌 / 平盘的家数
> 2. **多空持仓比**：全站多头持仓名义价值 ÷ 空头持仓名义价值（按最新价估值）
> 3. **恐慌贪婪指数（0~100）**：动量 30% + 市场广度 30% + 波动率 20% + RSI 20%

---

## 一、面板在哪看（入口）

| 页面 | 入口 | 展示形式 |
|------|------|----------|
| 量化平台 `http://127.0.0.1:8910` | 下方标签栏 **「市场情绪」**（在「策略扫描」旁边） | 三张大卡片：涨跌家数、多空持仓比（含多/空占比条）、恐慌贪婪指数（含四因子拆解）；每 4 秒自动刷新，切到该标签也会立即刷新 |
| SimMarket 交易端 `http://127.0.0.1:8810` | 左侧栏「市场」列表下方 **「市场情绪」** 卡片 | 紧凑三行：涨跌家数、多空持仓比、恐慌贪婪指数，随 2 秒行情轮询刷新 |
| SimMarket 控制台 `http://127.0.0.1:8810/admin` | **「概览」** 统计区 | 在原有统计卡片后追加 3 张：涨跌家数、多空持仓比、恐慌贪婪指数 |

> 说明：之前项目里没有独立的情绪面板，最接近的只有量化平台「策略扫描」的单币技术状态。
> 现在新增的是独立的「市场情绪」面板，策略扫描保持原样。

## 二、数据来源与计算口径

### 1. 涨跌家数

- 数据：SimMarket 全部交易对（16 个）的最新价与昨收基准（`market.symbols()` 的 `change_pct`）。
- 口径：`change_pct > 0` 记上涨，`< 0` 记下跌，`= 0` 记平盘；
  返回 `up / down / flat / total / up_ratio（上涨占比 = 涨 ÷ (涨 + 跌)）/ advance_decline_ratio（涨跌比）/ avg_change_pct（平均涨跌幅）`。
- 这是交易所层面的真实广度，不依赖任何策略或前端计算。

### 2. 多空持仓比

- 数据：SimMarket `positions` 表里的**全站真实持仓**（做多做空功能上线后 `qty` 带符号：正多负空），
  按 `symbols.last_price` 实时估值。
- 口径：
  - 多头名义价值 `long_value = Σ max(qty, 0) × 最新价`
  - 空头名义价值 `short_value = Σ |min(qty, 0)| × 最新价`
  - 多空比 `ratio = long_value ÷ short_value`（没有空头持仓时为 `null`，界面显示「仅多头」或「—」）
  - 多空占比 `long_pct / short_pct`，以及多头/空头持仓数与账户数
- 接入币交所时，量化平台直接透传交易所全站数据；本地模拟行情模式下退回「本账户纸面持仓」并在面板注明。

### 3. 恐慌贪婪指数（0~100）

| 因子 | 权重 | 计算方式 | 含义 |
|------|------|----------|------|
| 动量 | 30% | `clamp(50 + 全市场平均涨跌幅% × 5, 0, 100)` | 普涨偏贪婪，普跌偏恐慌 |
| 广度 | 30% | `上涨家数 ÷ (上涨 + 下跌) × 100` | 上涨家数占比 |
| 波动率 | 20% | `clamp(50 + (1 − 近24根波动率 ÷ 近168根基准波动率) × 50, 0, 100)` | 近期波动明显放大偏恐慌，平静偏贪婪 |
| RSI | 20% | 全市场 16 个交易对 RSI(14) 均值（Wilder 算法） | 超买偏贪婪，超卖偏恐慌 |

- 综合分 = `round(0.30×动量 + 0.30×广度 + 0.20×波动率 + 0.20×RSI)`，限制在 0~100。
- 标签：`0~24 极度恐慌`、`25~44 恐慌`、`45~55 中性`、`56~75 贪婪`、`76~100 极度贪婪`。
- 每个因子分数与波动率比值都会返回，面板底部展示拆解，方便核对不是拍脑袋数字。

## 三、接口

### SimMarket

```
GET /api/market/sentiment        （公开，无需登录）
```

返回示例：

```json
{
  "ok": true,
  "sentiment": {
    "ok": true,
    "ts": 1797323286,
    "updated_at": "2026-12-15 08:28:06",
    "symbol_count": 16,
    "advance_decline": {"up": 7, "down": 5, "flat": 4, "total": 16,
                        "up_ratio": 58.3, "advance_decline_ratio": 1.4,
                        "avg_change_pct": -0.01},
    "long_short": {"ratio": 2.808, "long_value": 47998.34, "short_value": 17091.15,
                   "long_pct": 73.7, "short_pct": 26.3,
                   "long_positions": 1, "short_positions": 1,
                   "long_accounts": 1, "short_accounts": 1},
    "fear_greed": {"index": 53, "label": "中性",
                   "components": {"momentum": 50.0, "breadth": 58.3,
                                  "volatility": 51.4, "rsi": 49.2},
                   "volatility_ratio": 0.972}
  }
}
```

### QuantCore

```
GET /api/market/sentiment
```

- 行情源是 SimMarket 时：调用交易所 `GET /api/market/sentiment`，原样返回并标记 `"source": "exchange"`。
- 本地模拟行情（`data.source = mock` 等）：返回 `"source": "local"` 的实时回退结果——
  涨跌家数与恐慌贪婪由行情源真实涨跌计算，多空持仓比来自当前纸面账户持仓（无持仓则 `null`），
  并在 `note` 中注明；交易所接口偶发失败时也退回本地并附上原因。
- 前端在初始化、每 4 秒、切到「市场情绪」标签时调用。

## 四、改动模块清单

### SimMarket
| 文件 | 改动 |
|------|------|
| `backend/services/sentiment_service.py`（新增） | 涨跌家数、多空持仓比、恐慌贪婪指数（动量/广度/波动率/RSI）计算 |
| `backend/api/routes.py` | 新增公开接口 `GET /api/market/sentiment` |
| `frontend/index.html` / `style.css` / `app.js` | 交易端左侧「市场情绪」紧凑卡片，接入 2 秒轮询 |
| `frontend/admin.js` | 控制台概览追加涨跌家数、多空持仓比、恐慌贪婪指数三张统计卡 |
| `tests/test_sentiment.py`（新增） | 5 个用例：无持仓比率为空、涨跌家数与行情一致、真实多空持仓比、市场涨跌驱动指数变化、HTTP 路由 |

### QuantCore
| 文件 | 改动 |
|------|------|
| `quantcore/data/simmarket_source.py` | 新增 `sentiment()` 读取交易所情绪接口 |
| `quantcore/api/app.py` | 新增 `App.sentiment()` 与本地回退 `_local_sentiment()` |
| `quantcore/api/server.py` | 注册 `GET /api/market/sentiment` 路由与处理器 |
| `frontend/index.html` / `style.css` / `app.js` | 下方标签栏新增「市场情绪」面板（三张卡片 + 因子拆解 + 自动刷新） |
| `tests/test_sentiment.py`（新增） | 6 个用例：本地回退三指标、本地纸面多空比、交易所数据优先、交易所失败回退、SimMarketSource 方法、路由注册 |

## 五、验证结果

- SimMarket：**80 个测试通过**（含本次新增情绪用例 5 个；其余为既有功能与重构回归用例）
- QuantCore：**107 个测试通过**（含本次新增情绪用例 6 个；其余为既有功能与重构回归用例）
- 端到端（临时副本、端口 8821/8911、暂停行情后比对）：
  - 在 SimMarket 用 demo 账号真实开多 BTC 0.5 个、开空 ETH 5 个 → 多空持仓比 2.808
    （多头 73.7% / 空头 26.3%，多空各 1 个持仓账户）
  - 涨跌家数 7↑ / 5↓ / 4→，恐慌贪婪指数 53「中性」
  - 量化平台 `GET /api/market/sentiment` 与交易所返回值逐字段完全一致（`source = exchange`）
  - 三个页面均已带上情绪面板入口与脚本调用

## 六、自动提交约定（本次实际执行）

- 提交时机：功能代码、前端、测试、文档全部完成且相关测试通过之后才提交，不提前提交半成品。
- 提交内容：按「功能代码 + 测试」与「文档」拆分提交；新文件（服务、测试、文档）全部纳入；
  不混入其他 agent 在 `QuantCore/backend` 等文件里的未完成改动。
- 本功能提交：
  1. `feat(sentiment): 新增真实市场情绪面板（涨跌家数/多空持仓比/恐慌贪婪指数）`
  2. `docs: 市场情绪面板实现说明`
