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

-- liq_map shadow book (research/STRATEGY_V2.md). Evidence tables: they are
-- written whether or not the signal is allowed to trade.
CREATE TABLE IF NOT EXISTS liqmap_snapshots (
    ts      INTEGER NOT NULL,
    symbol  TEXT    NOT NULL,
    mark    REAL,
    mid     REAL,
    row     TEXT    NOT NULL,        -- JSON feature row (see LiqMap.build_row)
    PRIMARY KEY (ts, symbol)
);

CREATE TABLE IF NOT EXISTS liqmap_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL    NOT NULL,
    symbol    TEXT    NOT NULL,
    kind      TEXT    NOT NULL,      -- exhaustion | ignition
    direction INTEGER NOT NULL,      -- +1 long, -1 short
    strength  REAL    NOT NULL,
    px0       REAL    NOT NULL,      -- book mid when the event fired
    row       TEXT    NOT NULL,      -- JSON feature row at the event
    r60       REAL,                  -- signed gross markout in bps at +60s ...
    r300      REAL,
    r900      REAL,
    r1800     REAL,
    r3600     REAL,
    mfe_bps   REAL,
    mae_bps   REAL,
    done      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_liqmap_events_ts ON liqmap_events(ts);

-- trend paper book (research/STRATEGY_V3.md). A separate virtual account:
-- nothing here is read or written by the scalp book.
CREATE TABLE IF NOT EXISTS trend_state (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trend_positions (
    coin    TEXT PRIMARY KEY,
    units   REAL NOT NULL,           -- signed, base units
    avg_px  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS trend_trades (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    coin     TEXT NOT NULL,
    side     TEXT NOT NULL,          -- buy | sell
    units    REAL NOT NULL,
    px       REAL NOT NULL,
    notional REAL NOT NULL,
    fee      REAL NOT NULL,
    reason   TEXT                    -- flip | resize
);

CREATE TABLE IF NOT EXISTS trend_equity (
    ts         INTEGER PRIMARY KEY,
    equity     REAL NOT NULL,
    gross      REAL NOT NULL,        -- sum |notional|
    net        REAL NOT NULL,        -- signed notional
    realized   REAL NOT NULL,
    unrealized REAL NOT NULL,
    fees       REAL NOT NULL,
    funding    REAL NOT NULL
);
