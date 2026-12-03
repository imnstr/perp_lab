CREATE TABLE IF NOT EXISTS trades (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                INTEGER NOT NULL,
    symbol            TEXT NOT NULL,
    side              TEXT NOT NULL,
    action            TEXT NOT NULL,          -- open|close|partial
    price             REAL NOT NULL,
    size_contracts    REAL NOT NULL,
    notional_usd      REAL NOT NULL,
    realized_pnl_usd  REAL,
    conviction        REAL,
    reason            TEXT,
    exchange_order_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_ts     ON trades(ts);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);

CREATE TABLE IF NOT EXISTS positions (
    symbol            TEXT PRIMARY KEY,
    side              TEXT NOT NULL,
    entry_price       REAL NOT NULL,
    size_contracts    REAL NOT NULL,
    notional_usd      REAL NOT NULL,
    stop_price        REAL,
    take_price        REAL,
    opened_ts         INTEGER NOT NULL,
    open_fees_usd     REAL NOT NULL DEFAULT 0,
    peak_price        REAL
);

CREATE TABLE IF NOT EXISTS signals_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    symbol     TEXT NOT NULL,
    signal     TEXT NOT NULL,
    value      REAL NOT NULL,
    meta       TEXT
);

CREATE INDEX IF NOT EXISTS idx_sigs_ts ON signals_history(ts);

CREATE TABLE IF NOT EXISTS state_snapshots (
    ts              INTEGER PRIMARY KEY,
    equity_usd      REAL NOT NULL,
    realized_usd    REAL NOT NULL,
    unrealized_usd  REAL NOT NULL,
    open_positions  INTEGER NOT NULL,
    drawdown_pct    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS config_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    patch_json TEXT NOT NULL,
    applied_by TEXT
);

CREATE TABLE IF NOT EXISTS events_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       INTEGER NOT NULL,
    level    TEXT NOT NULL,
    module   TEXT NOT NULL,
    message  TEXT NOT NULL
);
