-- =============================================================
--  SimMarket 模拟币交所 —— 数据库结构 (SQLite 3)
--  设计原则：
--    1) 资金与持仓的「可用 / 冻结」分离，挂单占用要冻结，撤单释放
--    2) 委托(orders) 与 成交(trades) 一对多，支持部分成交
--    3) 所有资金变动写入 cash_flows，可完整对账
--    4) K 线独立存储，重启后历史不丢，QuantCrypto 回测能接着用
-- =============================================================

PRAGMA foreign_keys = ON;

-- ------------------------- 用户与账户 -------------------------
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE,
    display_name  TEXT    NOT NULL DEFAULT '',
    password_hash TEXT    NOT NULL,
    salt          TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'trader',   -- trader | admin
    status        TEXT    NOT NULL DEFAULT 'active',
    created_at    TEXT    NOT NULL,
    last_login_at TEXT
);

-- 资金账户：cash 可用资金 / frozen_cash 挂单冻结资金
-- 杠杆字段：leverage 账户杠杆倍数；debt 借款本金；total_interest 累计利息；
--           last_interest_ts 上次计息时间（虚拟时钟 epoch 秒）
-- 口径：总资产（权益）= cash + frozen_cash + 持仓市值 - debt
CREATE TABLE IF NOT EXISTS accounts (
    user_id          INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    cash             REAL    NOT NULL DEFAULT 0,
    frozen_cash      REAL    NOT NULL DEFAULT 0,
    initial_capital  REAL    NOT NULL DEFAULT 0,
    realized_pnl     REAL    NOT NULL DEFAULT 0,
    total_fee        REAL    NOT NULL DEFAULT 0,
    leverage         REAL    NOT NULL DEFAULT 1,
    debt             REAL    NOT NULL DEFAULT 0,
    total_interest   REAL    NOT NULL DEFAULT 0,
    last_interest_ts INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT    NOT NULL
);

-- ------------------------- 交易对与行情 -------------------------
CREATE TABLE IF NOT EXISTS symbols (
    symbol     TEXT PRIMARY KEY,
    name       TEXT    NOT NULL,
    base       TEXT    NOT NULL,
    quote      TEXT    NOT NULL DEFAULT 'USDT',
    sector     TEXT    NOT NULL DEFAULT '',
    ref_price  REAL    NOT NULL,
    volatility REAL    NOT NULL DEFAULT 0.012,
    drift      REAL    NOT NULL DEFAULT 0,
    last_price REAL    NOT NULL,
    prev_close REAL    NOT NULL DEFAULT 0,
    open       REAL    NOT NULL DEFAULT 0,
    high       REAL    NOT NULL DEFAULT 0,
    low        REAL    NOT NULL DEFAULT 0,
    volume     REAL    NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS klines (
    symbol TEXT    NOT NULL,
    ts     INTEGER NOT NULL,
    open   REAL    NOT NULL,
    high   REAL    NOT NULL,
    low    REAL    NOT NULL,
    close  REAL    NOT NULL,
    volume REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, ts)
);

-- ------------------------- 委托与成交 -------------------------
CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    symbol          TEXT    NOT NULL,
    side            TEXT    NOT NULL,               -- buy | sell
    direction       TEXT    NOT NULL DEFAULT 'long', -- long 做多 | short 做空
    type            TEXT    NOT NULL,               -- limit | market
    price           REAL    NOT NULL DEFAULT 0,     -- 限价；市价单记 0
    qty             REAL    NOT NULL,
    filled_qty      REAL    NOT NULL DEFAULT 0,
    avg_fill_price  REAL    NOT NULL DEFAULT 0,
    filled_amount   REAL    NOT NULL DEFAULT 0,
    fee             REAL    NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL,               -- pending | partial | filled | cancelled | rejected
    reject_reason   TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user   ON orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, symbol);

CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    symbol     TEXT    NOT NULL,
    side       TEXT    NOT NULL,
    price      REAL    NOT NULL,
    qty        REAL    NOT NULL,
    amount     REAL    NOT NULL,
    fee        REAL    NOT NULL DEFAULT 0,
    liquidity  TEXT    NOT NULL DEFAULT 'taker',    -- taker 吃单 | maker 挂单
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_user ON trades(user_id, created_at DESC);

-- ------------------------- 持仓 -------------------------
-- qty 带符号：正数 = 多头（做多），负数 = 空头（做空）
-- frozen_qty 记被未成交平仓挂单冻结的数量（绝对值）：
--   多头卖出挂单冻结多头持仓；平空买入挂单冻结空头持仓（另外还冻结现金）
CREATE TABLE IF NOT EXISTS positions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    symbol       TEXT    NOT NULL,
    qty          REAL    NOT NULL DEFAULT 0,
    frozen_qty   REAL    NOT NULL DEFAULT 0,        -- 平仓挂单冻结的数量（绝对值）
    avg_cost     REAL    NOT NULL DEFAULT 0,        -- 摊薄成本（含手续费）
    realized_pnl REAL    NOT NULL DEFAULT 0,
    opened_at    TEXT,
    updated_at   TEXT,
    UNIQUE(user_id, symbol)
);

-- ------------------------- 资金流水 -------------------------
CREATE TABLE IF NOT EXISTS cash_flows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    type         TEXT    NOT NULL,   -- deposit | buy | sell | fee | adjust | borrow | repay | liquidation
    amount       REAL    NOT NULL,   -- 正数入账，负数出账
    balance      REAL    NOT NULL,
    ref_order_id INTEGER,
    remark       TEXT    NOT NULL DEFAULT '',
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_flows_user ON cash_flows(user_id, created_at DESC);

-- ------------------------- 辅助表 -------------------------
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 资产快照：每个「结算周期」每个账户一条，调试台靠它堆出资产曲线
CREATE TABLE IF NOT EXISTS asset_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    period       TEXT    NOT NULL,              -- 结算周期键，如 2026-12-14 00:00
    day          TEXT    NOT NULL,              -- 该周期对应的虚拟日期
    total_asset  REAL    NOT NULL,
    cash         REAL    NOT NULL,
    frozen_cash  REAL    NOT NULL DEFAULT 0,
    market_value REAL    NOT NULL DEFAULT 0,
    debt         REAL    NOT NULL DEFAULT 0,    -- 期末负债（总资产已扣除）
    pnl          REAL    NOT NULL DEFAULT 0,    -- 相对上一个周期的盈亏
    created_at   TEXT    NOT NULL,
    UNIQUE(user_id, period)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_period ON asset_snapshots(period DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id   INTEGER,
    actor_name TEXT    NOT NULL DEFAULT '',
    action     TEXT    NOT NULL,
    detail     TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL
);
