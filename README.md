# QuantSimCrypto — English Overview

**QuantSimCrypto** is a zero-dependency Python 3.9+ platform that pairs **QuantCore**, a lookahead-free quantitative backtester, with **SimMarket**, a time-accelerated simulated crypto exchange. Both services run on the Python standard library alone.

**QuantCore** (port **8910**) covers strategy setup, historical backtests, paper matching, and a browser UI. Signals are generated at bar close and filled at the next bar’s open. Paper matching and SimMarket walk a synthetic multi-level order book, so large orders can partial-fill, pay distinct maker/taker fees, and incur slippage as they consume depth. Risk rules apply intraday stop-loss, take-profit, trailing stops, and a same-day loss circuit breaker. Reports include total and annualized return, maximum drawdown, Sharpe, Sortino, Calmar, win rate, payoff, profit factor, and excess return versus an equal-weight benchmark.

**SimMarket** (port **8810**) is a local simulated exchange with accounts, klines, and an admin console at `/admin`. The console can pause, accelerate, step, and jump market time, fast-forward ticks, and settle accounts manually, on a cycle, or after a time jump.

**Quick start**

```
cd QuantCore && python run.py
cd SimMarket && python run.py
python tools/launch.py
```

QuantCore listens on `http://127.0.0.1:8910`. SimMarket listens on `http://127.0.0.1:8810`.

Full documentation follows below in Chinese.

---

# QuantSimCrypto · 虚拟货币量化策略模拟与交易验证平台

两个可以独立运行、也可以连起来用的系统：

| 目录 | 是什么 | 端口 | 先看哪个 |
|------|--------|------|---------|
| `QuantCore/` | **量化平台**：策略编写、历史回测、模拟撮合、绩效统计、网页界面 | 8910 | [`QuantCore/README.md`](QuantCore/README.md) |
| `SimMarket/` | **模拟币交所**：订单簿撮合、账户资金、K 线、时间加速与调试台、交易终端 | 8810 | [`SimMarket/README.md`](SimMarket/README.md) |

```
┌────────────────────────┐        委托 / 回执        ┌──────────────────────┐
│      QuantCore         │  ───────────────────▶   │      SimMarket       │
│  策略 → 风控 → 撮合      │  ◀───────────────────   │  订单簿 · 账户 · K线  │
│  账本 · 绩效 · 可视化    │        行情 / 成交        │  时间加速 · 交易终端  │
└────────────────────────┘                          └──────────────────────┘
```

## 最快上手

双击根目录的 **`一键启动.bat`**，会出现一个中文菜单：

- **1** 离线演示：只开量化平台，用内置模拟行情，不依赖任何东西
- **2** 完整联动：先开模拟币交所，再开量化平台连上去
- **3** 只开模拟币交所
- **0** 退出

启动器会自己等每个服务「真的就绪」再往下走，端口被占用或启动失败会直接说明原因。
菜单和启动逻辑在 `tools/launch.py`（`.bat` 只负责找 Python，保持纯英文，
避免中文批处理在 GBK 控制台下乱码）。

**标签页由启动器统一打开**（被拉起的服务都带 `--no-open`，自己不会再开浏览器）：

| 菜单 | 自动打开的标签页 |
|------|------------------|
| 1 离线演示 | 量化平台 `http://127.0.0.1:8910`（1 个） |
| 2 完整联动 | 量化平台、控制台 `http://127.0.0.1:8810/admin`、交易端 `http://127.0.0.1:8810`（**正好 3 个**） |
| 3 只开币交所 | 控制台、交易端（2 个） |

同一地址只开一次，不会再出现重复或多余的标签页。不想自动开浏览器可以加参数：
`python tools\launch.py --no-browser`。

三个页面各自带独立的标签页图标：量化平台（赤陶 Q）、交易端（深墨 S）、控制台（深墨滑块）。

也可以手动启动：

```
cd QuantCore && python run.py
cd SimMarket && python run.py
```

只需要 Python 3.9+，**不需要安装任何第三方库**。

## 这个项目能做什么

- **策略编写与配置**：三档内置策略（双均线 / RSI 均值回归 / 通道突破）
  参数可视化调整；另外可以用「指标 + 比较符 + 且或」拼出自定义策略，不用写代码
- **历史行情回测**：信号下一根开盘成交（无未来函数）、盘中止损止盈、
  移动止损、当日熔断、滑点与手续费，全部计入
- **模拟撮合与交易验证**：合成订单簿逐档成交、支持部分成交、
  taker/maker 两种费率、挂单对账；接上 SimMarket 后委托真的进交易所撮合
- **调试台（把时间当旋钮）**：独立控制台 `http://127.0.0.1:8810/admin`，
  暂停/播放、加速档位、手动步进、跳转时刻、行情快进、
  结算（手动 / 按周期自动 / 时间瞬移后补算）、资产快照；
  本来要跑几个月的验证，几十秒跑完
- **绩效统计与可视化**：收益、年化、最大回撤、夏普、索提诺、卡玛、
  胜率、盈亏比、利润因子、基准超额；净值/回撤/K 线三种图表
- **做多做空（双向持仓）**：交易端与量化平台都支持做多 / 做空，
  开多、平多、开空、平空四种操作；空头同样受杠杆保证金与维持保证金强平约束，
  内置策略可勾选「允许做空」。详见 [`docs/LONG_SHORT.md`](docs/LONG_SHORT.md)
- **市场情绪面板（控制台）**：真实数据实时计算的 **涨跌家数**、**多空持仓比**（全站真实持仓估值）、
  **恐慌贪婪指数**（动量/广度/波动率/RSI 四因子）；只在 SimMarket 控制台（/admin）顶部展示。
  详见 [`docs/SENTIMENT.md`](docs/SENTIMENT.md)
- **加杠杆（保证金交易）**：账户级 1x~100x 杠杆（默认 1x 完全兼容旧行为）。
  买入按「名义/杠杆 + 手续费」校验保证金，现金不足自动借入；卖出/撤单自动还款；
  按虚拟时间计息（0.05%/天）；权益/持仓市值跌破 0.5% 强制平仓。
  量化平台（回测 + 纸面盘 + 接币交所）与 SimMarket 交易端/控制台口径一致，
  详见 [`docs/LEVERAGE.md`](docs/LEVERAGE.md)

## 目录结构

```
QuantSimCrypto/
├── LICENSE                   MITNC-1.0 许可证
├── 一键启动.bat              菜单式启动脚本
├── docs/LEVERAGE.md          加杠杆（保证金）实现方案与接入说明
├── docs/LONG_SHORT.md        做多做空（双向持仓）实现说明
├── docs/TIME_ACCELERATION.md 时间加速行情波动修复说明
├── docs/SENTIMENT.md         市场情绪面板实现说明
├── QuantCore/                量化平台（详见其 README）
│   ├── quantcore/            内核 / 数据 / 通道 / 策略 / 引擎 / 接口
│   ├── frontend/             网页界面（纯原生）
│   ├── tests/                单元测试 + 接口冒烟测试
│   └── docs/INTEGRATION.md   对接说明与接口清单
└── SimMarket/                模拟币交所（详见其 README）
    ├── backend/              数据库 / 行情 / 撮合 / 接口
    └── frontend/             交易终端（纯原生）
```

## 一句提醒

两套系统都是**学习与验证工具**，不是投资建议。
回测好看不代表实盘能赚，模拟盘的成交也不等于真实市场的成交。

## 许可证

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

本项目采用 **MITNC-1.0**（MIT + NO CLAUDE License）许可。完整条款见 [`LICENSE`](LICENSE)。
