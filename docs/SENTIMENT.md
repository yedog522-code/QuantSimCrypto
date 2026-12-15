# 市场情绪面板（控制台）· 实现说明

> 市场情绪**只放在 SimMarket 控制台（/admin）**，作为控制台顶部的独立面板。
> 三项指标全部由真实行情与真实持仓实时计算，没有随机数或写死的示例值：
>
> 1. **涨跌家数**：16 个交易对里上涨 / 下跌 / 平盘的家数
> 2. **多空持仓比**：全站多头持仓名义价值 ÷ 空头持仓名义价值（按最新价估值）
> 3. **恐慌贪婪指数（0~100）**：动量 30% + 市场广度 30% + 波动率 20% + RSI 20%

---

## 一、入口

打开 `http://127.0.0.1:8810/admin`（交易端右上角「控制台」按钮），用管理员账号登录后，
**页面最上方第一块就是「市场情绪」面板**（在「概览」上面）：

- 三张卡片：涨跌家数、多空持仓比、恐慌贪婪指数，各带进度条与明细
- 每 2 秒随控制台轮询自动刷新
- 数据来自 `GET /api/market/sentiment`（SimMarket 后端实时计算）
- 量化平台（8910）与 SimMarket 交易端（8810）**不再展示**情绪面板

> 样式按控制台自己的版式单独写（`admin.css` 里的 `.sent-*`），不要求和别处一致。

## 二、数据来源与计算口径

### 1. 涨跌家数

- 数据：SimMarket 全部交易对（16 个）最新价与昨收基准（`market.symbols()` 的 `change_pct`）。
- 口径：`change_pct > 0` 记上涨，`< 0` 记下跌，`= 0` 记平盘；
  返回 `up / down / flat / total / up_ratio（上涨占比 = 涨 ÷ (涨 + 跌)）/ advance_decline_ratio（涨跌比）/ avg_change_pct（平均涨跌幅）`。

### 2. 多空持仓比

- 数据：SimMarket `positions` 表里的**全站真实持仓**（`qty` 带符号：正多负空），
  按 `symbols.last_price` 实时估值。
- 口径：
  - 多头名义价值 `long_value = Σ max(qty, 0) × 最新价`
  - 空头名义价值 `short_value = Σ |min(qty, 0)| × 最新价`
  - 多空比 `ratio = long_value ÷ short_value`（没有空头持仓时为 `null`，面板显示「仅多头」或「—」）
  - 多空占比 `long_pct / short_pct`，以及多头/空头持仓数与账户数

### 3. 恐慌贪婪指数（0~100）

| 因子 | 权重 | 计算方式 | 含义 |
|------|------|----------|------|
| 动量 | 30% | `clamp(50 + 全市场平均涨跌幅% × 5, 0, 100)` | 普涨偏贪婪，普跌偏恐慌 |
| 广度 | 30% | `上涨家数 ÷ (上涨 + 下跌) × 100` | 上涨家数占比 |
| 波动率 | 20% | `clamp(50 + (1 − 近24根波动率 ÷ 近168根基准波动率) × 50, 0, 100)` | 近期波动明显放大偏恐慌，平静偏贪婪 |
| RSI | 20% | 全市场 16 个交易对 RSI(14) 均值（Wilder 算法） | 超买偏贪婪，超卖偏恐慌 |

- 综合分 = `round(0.30×动量 + 0.30×广度 + 0.20×波动率 + 0.20×RSI)`，限制在 0~100。
- 标签：`0~24 极度恐慌`、`25~44 恐慌`、`45~55 中性`、`56~75 贪婪`、`76~100 极度贪婪`。
- 每个因子分数与波动率比值都会返回，面板底部展示因子拆解。

## 三、接口

```
GET http://127.0.0.1:8810/api/market/sentiment        （公开，无需登录）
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

## 四、改动模块清单

### SimMarket（保留）
| 文件 | 改动 |
|------|------|
| `backend/services/sentiment_service.py`（新增） | 涨跌家数、多空持仓比、恐慌贪婪指数（动量/广度/波动率/RSI）计算 |
| `backend/api/routes.py` | 新增公开接口 `GET /api/market/sentiment` |
| `frontend/admin.html` / `admin.css` / `admin.js` | 控制台顶部新增独立「市场情绪」面板（三张卡片 + 进度条 + 因子拆解），2 秒轮询刷新 |
| `tests/test_sentiment.py`（新增） | 5 个用例：无持仓比率为空、涨跌家数与行情一致、真实多空持仓比、市场涨跌驱动指数变化、HTTP 路由 |

### 已撤掉的入口（只保留控制台）
- QuantCore：删除 `App.sentiment()` / 本地回退、`GET /api/market/sentiment` 路由、
  `SimMarketSource.sentiment()`、前端「市场情绪」标签与面板、`tests/test_sentiment.py`
- SimMarket 交易端：删除左侧「市场情绪」紧凑卡片及对应样式/脚本
- 文档与 README 同步改为「只在控制台」

## 五、验证结果

- SimMarket：**80 个测试通过**（含情绪用例 5 个）
- QuantCore：**101 个测试通过**（已移除情绪测试，恢复为既有 + 重构回归用例）
- tools：5 个测试通过
- 端到端（临时副本、端口 8821、暂停行情后比对）：
  - 在 SimMarket 用 demo 账号真实开多 BTC 0.5 个、开空 ETH 5 个 → 多空持仓比 2.808
    （多头 73.7% / 空头 26.3%，多空各 1 个持仓账户）
  - 涨跌家数 7↑ / 5↓ / 4→，恐慌贪婪指数 53「中性」
  - 控制台页面 `/admin` 含 `sentimentBlock` / `sentPanel`，`admin.js` 调用 `/api/market/sentiment`
  - 量化平台与交易端页面已无情绪面板入口

## 六、自动提交

- 提交时机：功能改动与文档全部完成、全套测试通过之后才提交，不提前提交半成品。
- 本次提交：
  1. `refactor(sentiment): 市场情绪只保留在控制台`（控制台独立面板 + 撤掉量化平台/交易端入口）
  2. `docs: 市场情绪面板改为仅控制台说明`
