# 时间加速下的行情波动修复说明

## 一、问题现象

在 SimMarket 调试台 / QuantCore 时间面板开启时间加速后，K 线图看起来几乎不波动：

- 1800×（60 分钟/tick）与 7200×（240 分钟/tick）下，1 小时 K 线是一排**零振幅平线**
  （open = high = low = close），没有实体也没有上下影线；
- 手动「步进 +60 分钟」「跳转」以及旧的「快进」只推进时钟，**价格完全不动**，
  被跳过的 K 线用前收价补成平线；
- 暂停再恢复后虚拟时间会多跳一段（暂停时长被算了两遍）。

## 二、问题原因

### 1. 高倍加速时每根 1 小时 K 线只采到一个价格（主因）

`SimMarket/backend/market.py` 原来的 `tick()` 每个 tick 只算一次价格，然后
`_update_kline()` 把这一个价格写进当前小时桶：

- 实时档（2 秒/tick）：一小时有 1800 个采样点 → K 线有正常实体和影线；
- 30×（1 分钟/tick）：60 个采样点 → 正常；
- 1800×（60 分钟/tick）：每小时只有 1 个采样点 → 新桶直接以该价格创建
  `open=high=low=close`，之后不再更新 → **每根 K 线都是零振幅平线**；
- 7200×（240 分钟/tick）：一次跨 4 小时，跳过的小时被补成前收价平线，
  剩下的桶同样只有一个采样点 → 几乎全是平线。

同时日高/日低、成交量也只记录每 tick 一个点，K 线的最高/最低价失真，
依赖 high/low 的策略（ATR 止损、通道突破）也会跟着失真。

### 2. 手动步进 / 跳转 / 快进只改时钟，不推价格（主因）

- `SimMarket/backend/services/debug_service.py` 的 `step()` / `jump_to()` 只调用
  `clock.step()` / `clock.jump()`，行情引擎完全不知道时间跳了；
- `SimMarket/backend/services/admin_service.py` 的旧版时间接口
  `/api/market/clock`（QuantCore 时间面板在用）的 `step` / `jump` / `fast_forward`
  同样只拨时钟，`fast_forward` 甚至只是 `clock.step(count * 60)`；
- 下一个 tick 的波动幅度又只按 `clock.seconds_per_tick()`（档位）计算，
  不会把刚才跳过的虚拟时间补上，所以价格看起来没动，K 线则被补成平线。

### 3. 暂停恢复时 offset 算了两遍（次因）

`ExchangeClock.set_paused(False)` 原来写的是 `offset += 暂停时长`。
`now = 真实时间 + offset`，真实时间本身已经走过了暂停时长，再加一遍 offset，
恢复瞬间虚拟时间会向前跳 `2 × 暂停时长`；加速档位下这会让下一次 tick 误以为
经过了很长时间，价格突然跳一大段。正确做法是 `offset -= 暂停时长`（不低于 0）。

## 三、修复方案

全部改在 SimMarket（QuantCore 的 K 线与行情本来就来自 SimMarket，自动受益）。

### 1. 子步模拟（`MarketEngine._step_span`）

把一段虚拟时间切成 **≤ 5 分钟** 的虚拟子步（`config.KLINE_SUB_STEP_SECONDS = 300`）：

- 每个子步按 `sqrt(子步秒数 / 3600)` 缩放波动率推一次价格（与原来按时间缩放的口径一致）；
- 每个子步按同一套波动率模型生成上下影线，更新日内 high/low/volume 和 K 线 OHLC；
- 子步的成交额/成交量按 `子步秒数 / TICK_INTERVAL` 缩放，使不同加速档位的每小时成交量口径一致；
- 每个子步都写入对应小时 K 线的 open/high/low/close，因此：
  - 1800× / 7200× 下每根 1 小时 K 线有约 12 个采样点 + 影线，不再出现零振幅平线；
  - 跳过整点的情况基本消失，补桶逻辑只作为异常回拨的兜底保留；
- 落盘从「每个子步一次 SQL」改为**每个 tick 一个事务、一次 `executemany`** 批量写入。

### 2. tick 用真实虚拟时间差驱动

`tick()` 用 `now - self._last_ts` 计算实际经过的虚拟秒数（不再只用档位配置），
因此档位推进、真实等待、手动跳转后的第一跳都会按实际经过的时间波动；
行情暂停时 `force=True` 的单步仍按原来的最小 tick 间隔推进，保持暂停语义。

### 3. 步进 / 跳转 / 快进同步模拟行情（`simulate_elapsed`）

新增 `MarketEngine.simulate_elapsed()`，与 `tick()` 共用同一套子步模型：

- 调试台 `step` / `jump` / 批量结算（连过 N 个周期）后调用；
- 旧版 `/api/market/clock` 的 `step` / `jump` / `fast_forward` 后调用
  （QuantCore 时间面板的「步进 +60 分钟」与 `fast_forward` 因此会真正推动行情）；
- 单次最多模拟 30 天（`MAX_ADVANCE_MINUTES`），避免异常跨度卡住线程；
- 行情暂停时保持价格冻结，只把基准时间对齐；
- 「回到实时」调用 `reset_clock_baseline()` 对齐时间基准。

### 4. 其他

- `admin_service.time_control` 的 `fast_forward` 修正 `count=0` 被 `or 24` 吞掉的问题，
  并校验 `1 ~ 720` 小时；
- `ExchangeClock.set_paused` 修复 offset 双倍计算（`offset = max(0, offset - 暂停时长)`）；
- QuantCore 时间面板提示文案与 SimMarket 调试台文案同步说明「步进/跳转会模拟行情」。

## 四、涉及范围

| 文件 | 改动 |
|------|------|
| `SimMarket/backend/config.py` | 新增 `KLINE_SUB_STEP_SECONDS = 300.0` |
| `SimMarket/backend/market.py` | `_step_span` 子步模拟（价格 + 影线 + K 线）、`tick` 按虚拟时间差驱动、`simulate_elapsed`、`reset_clock_baseline`、`_update_kline` 改为内存更新并返回脏桶、`_flush` 批量落盘 |
| `SimMarket/backend/services/debug_service.py` | 步进 / 跳转后调用 `simulate_elapsed()`；回到实时对齐基准；批量结算每跨一个周期模拟行情 |
| `SimMarket/backend/services/admin_service.py` | 旧版时间接口 `step/jump/reset/fast_forward` 接入 `simulate_elapsed()` 与参数校验 |
| `SimMarket/backend/clock.py` | 暂停恢复 offset 修复 |
| `SimMarket/frontend/admin.html`、`QuantCore/frontend/app.js` | 提示文案更新 |
| `SimMarket/tests/test_time_volatility.py`（新增） | 8 个回归用例（见下） |
| `docs/TIME_ACCELERATION.md` | 本说明 |

未改动：QuantCore 的账本/策略/引擎核心逻辑（它消费 SimMarket 的 K 线与报价，自动获得修复后的波动）；
未做性能优化（按要求留给另一个 agent，当前实现已避免每个子步写库）。

## 五、修复前后对比（实测 BTC/USDT）

| 档位 | 修复前 K 线平线数 / 平均振幅 | 修复后 K 线平线数 / 平均振幅 |
|------|-------------------------------|-------------------------------|
| 实时（0） | 0/40，1.46% | 0/40，1.55% |
| 30×（1 分钟/tick） | 0/40，1.45% | 0/40，1.55% |
| 450×（15 分钟/tick） | 0/40，1.35% | 0/40，1.61% |
| 1800×（60 分钟/tick） | **40/40 全平，0.00%** | **0/40，1.44%** |
| 7200×（240 分钟/tick） | **40/40 全平，0.00%** | **0/40，1.42%** |

手动步进 +60 分钟：修复前价格不变、K 线补成平线；修复后价格按 1 小时波动率真实变化
（实测 +0.62%），新生成的 3 根 K 线均有实体/影线。旧接口 `fast_forward` 2 小时同样推动价格（实测 +0.83%）。

## 六、修复后预期表现

1. 任意加速档位（30× ~ 7200×）下，K 线图都有正常实体和上下影线，平均小时振幅与实时档接近，
   不再出现整排零振幅平线；
2. 量化平台 K 线图、策略扫描、依赖 high/low 的指标（ATR、通道突破）在加速行情下数据正常；
3. 调试台「步进 / 跳转 / 连过 N 周期结算」、QuantCore 时间面板「步进 +60 分钟 / 快进」
   都会同步模拟这段时间的行情，价格与 K 线随虚拟时间一起变化（结算快照不再是平线）；
4. 暂停期间价格保持冻结；恢复后虚拟时间从冻结时刻无缝继续，不会多跳一段；
5. 行情暂停时的手动步进仍只拨表不动价（保持原暂停语义）。

## 七、测试

- 新增 `SimMarket/tests/test_time_volatility.py` 8 个用例：
  - 1800×/7200× 下 K 线无零振幅、平均振幅 > 0.3%、价格有变化；
  - 落盘后的 K 线同样有振幅与成交量；
  - 步进 +60 分钟、跳转 +3 小时、旧接口 step/fast_forward 都推动价格并生成非平线 K 线；
  - 旧接口 fast_forward 非法参数被拒绝；
  - 暂停恢复不双倍跳时；暂停时步进价格不动。
- SimMarket 全部 **80 个测试通过**；QuantCore 101 个、tools 5 个测试保持通过。
