-- =====================================================================
-- Fintech Portfolio Risk Engine : schema + reference data
-- Engine: SQLite 3.35+ (window functions, UPSERT, math functions)
-- Build order: schema.sql -> triggers.sql -> seed_data.sql -> views_*.sql
-- =====================================================================
PRAGMA foreign_keys = ON;

DROP TABLE IF EXISTS risk_alerts;
DROP TABLE IF EXISTS risk_snapshots;
DROP TABLE IF EXISTS realized_pnl;
DROP TABLE IF EXISTS transactions;
DROP TABLE IF EXISTS holdings;
DROP TABLE IF EXISTS scenario_shocks;
DROP TABLE IF EXISTS scenarios;
DROP TABLE IF EXISTS portfolio_limits;
DROP TABLE IF EXISTS target_allocations;
DROP TABLE IF EXISTS prices;
DROP TABLE IF EXISTS portfolios;
DROP TABLE IF EXISTS assets;
DROP TABLE IF EXISTS asset_classes;
DROP TABLE IF EXISTS engine_state;
DROP TABLE IF EXISTS risk_config;

-- ---------------------------------------------------------------------
-- Reference data
-- ---------------------------------------------------------------------
CREATE TABLE asset_classes (
    asset_class   TEXT PRIMARY KEY,
    is_cash       INTEGER NOT NULL DEFAULT 0,
    display_order INTEGER NOT NULL
);
INSERT INTO asset_classes VALUES
 ('Cash', 1, 1), ('Bond', 0, 2), ('Stock', 0, 3), ('Commodity', 0, 4), ('Crypto', 0, 5);

CREATE TABLE assets (
    asset_id      INTEGER PRIMARY KEY,
    ticker        TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    asset_class   TEXT NOT NULL REFERENCES asset_classes(asset_class),
    sector        TEXT,
    is_benchmark  INTEGER NOT NULL DEFAULT 0     -- benchmark index: used for beta / rolling correlation, never held
);

-- One closing price per asset per day. Cash is priced at 1.0.
-- Append new rows (e.g. from a market-data feed) and every view recalculates.
CREATE TABLE prices (
    asset_id    INTEGER NOT NULL REFERENCES assets(asset_id),
    price_date  TEXT    NOT NULL,                -- ISO date YYYY-MM-DD
    close       REAL    NOT NULL CHECK (close > 0),
    PRIMARY KEY (asset_id, price_date)
);
CREATE INDEX idx_prices_date ON prices(price_date);

CREATE TABLE portfolios (
    portfolio_id  INTEGER PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    description   TEXT,
    base_ccy      TEXT NOT NULL DEFAULT 'USD'
);

-- Target (policy) weights by asset class. Classes not listed default to 0%.
CREATE TABLE target_allocations (
    portfolio_id   INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
    asset_class    TEXT    NOT NULL REFERENCES asset_classes(asset_class),
    target_weight  REAL    NOT NULL CHECK (target_weight BETWEEN 0 AND 1),
    PRIMARY KEY (portfolio_id, asset_class)
);

-- Risk mandate per portfolio (used by v_limit_breaches)
CREATE TABLE portfolio_limits (
    portfolio_id    INTEGER PRIMARY KEY REFERENCES portfolios(portfolio_id),
    max_vol         REAL NOT NULL,   -- annualised volatility
    max_risk_score  REAL NOT NULL,   -- Risk Exposure Score (0-100)
    max_var95       REAL NOT NULL,   -- 1-day 95% historical VaR, fraction of portfolio value
    max_drawdown    REAL NOT NULL    -- peak-to-trough over the lookback window (positive fraction)
);

-- ---------------------------------------------------------------------
-- Ledger: transactions drive holdings (see triggers.sql)
-- ---------------------------------------------------------------------
CREATE TABLE holdings (
    portfolio_id  INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
    asset_id      INTEGER NOT NULL REFERENCES assets(asset_id),
    quantity      REAL    NOT NULL CHECK (quantity >= 0),
    avg_cost      REAL    NOT NULL,          -- weighted-average cost per unit
    PRIMARY KEY (portfolio_id, asset_id)
);

CREATE TABLE transactions (
    txn_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio_id  INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
    asset_id      INTEGER NOT NULL REFERENCES assets(asset_id),
    trade_date    TEXT    NOT NULL,
    side          TEXT    NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity      REAL    NOT NULL CHECK (quantity > 0),
    price         REAL    NOT NULL CHECK (price > 0),
    note          TEXT
);

CREATE TABLE realized_pnl (
    txn_id        INTEGER PRIMARY KEY REFERENCES transactions(txn_id),
    portfolio_id  INTEGER NOT NULL,
    asset_id      INTEGER NOT NULL,
    trade_date    TEXT    NOT NULL,
    quantity      REAL    NOT NULL,
    proceeds      REAL    NOT NULL,
    cost_basis    REAL    NOT NULL,
    pnl           REAL    NOT NULL
);

-- ---------------------------------------------------------------------
-- Stress-test scenarios. Shock precedence: asset > sector > class > 0
-- ---------------------------------------------------------------------
CREATE TABLE scenarios (
    scenario_id  INTEGER PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    description  TEXT
);
CREATE TABLE scenario_shocks (
    scenario_id  INTEGER NOT NULL REFERENCES scenarios(scenario_id),
    level        TEXT    NOT NULL CHECK (level IN ('asset', 'sector', 'class')),
    key          TEXT    NOT NULL,           -- ticker, sector name or asset class
    shock        REAL    NOT NULL,           -- price change, e.g. -0.30 = -30%
    PRIMARY KEY (scenario_id, level, key)
);

INSERT INTO scenarios (scenario_id, name, description) VALUES
 (1, 'Equity crash',     'Broad equity sell-off with crypto contagion; bonds and gold act as havens'),
 (2, 'Crypto winter',    'Prolonged digital-asset drawdown with mild equity spillover'),
 (3, 'Tech sell-off',    'Mega-cap tech de-rating; other equities fall less'),
 (4, 'Rate shock',       '+200bp surprise: bonds and long-duration growth stocks reprice'),
 (5, 'Inflation spike',  'Stagflation: stocks and bonds fall together, commodities and energy rise'),
 (6, 'Risk-on rally',    'Broad risk appetite: equities and crypto surge');

INSERT INTO scenario_shocks (scenario_id, level, key, shock) VALUES
 (1,'class','Stock',-0.30),(1,'class','Crypto',-0.50),(1,'class','Bond', 0.03),(1,'class','Commodity', 0.05),
 (2,'class','Crypto',-0.70),(2,'class','Stock',-0.05),
 (3,'sector','Technology',-0.30),(3,'class','Stock',-0.08),(3,'class','Crypto',-0.20),
 (4,'class','Bond',-0.08),(4,'sector','Technology',-0.18),(4,'class','Stock',-0.10),(4,'class','Crypto',-0.15),(4,'class','Commodity',-0.03),
 (5,'class','Stock',-0.12),(5,'class','Bond',-0.10),(5,'class','Commodity',0.15),(5,'sector','Energy',0.10),(5,'class','Crypto',-0.20),
 (6,'class','Stock',0.15),(6,'class','Crypto',0.40),(6,'class','Bond',-0.01);

-- ---------------------------------------------------------------------
-- Engine configuration (tune here; no query edits needed)
-- ---------------------------------------------------------------------
CREATE TABLE risk_config (
    key    TEXT PRIMARY KEY,
    value  REAL NOT NULL,
    note   TEXT
);
INSERT INTO risk_config (key, value, note) VALUES
 ('trading_days',      252,   'Annualisation factor'),
 ('lookback_days',     252,   'Trailing window (trading days) used for all statistics'),
 ('min_history',       60,    'Minimum return observations required for a valid calculation'),
 ('rf_rate',           0.04,  'Annual risk-free rate for Sharpe / Sortino'),
 -- risk score
 ('vol_cap',           0.40,  'Annualised volatility that maps to a volatility sub-score of 100'),
 ('cvar_cap',          0.05,  '1-day 95% CVaR (fraction of value) that maps to a tail sub-score of 100'),
 ('w_vol',             0.40,  'Risk score weight: volatility'),
 ('w_conc',            0.25,  'Risk score weight: concentration (HHI of non-cash holdings)'),
 ('w_corr',            0.15,  'Risk score weight: weighted average pairwise correlation'),
 ('w_tail',            0.20,  'Risk score weight: tail risk (1-day 95% CVaR)'),
 ('band_low_max',      20,    'Risk score below this = LOW'),
 ('band_mod_max',      40,    'Risk score below this = MODERATE'),
 ('band_high_max',     60,    'Risk score below this = HIGH, otherwise EXTREME'),
 -- diversification flags
 ('single_asset_cap',  0.30,  'Flag any single non-cash holding above this weight'),
 ('sector_cap',        0.50,  'Flag any equity sector above this weight of the portfolio'),
 ('crypto_cap',        0.20,  'Flag crypto class weight above this'),
 ('corr_flag',         0.60,  'Flag weighted average pairwise correlation above this'),
 ('min_effective_n',   4.5,   'Flag if effective number of holdings (1/HHI) is below this'),
 ('cash_floor',        0.04,  'Flag cash buffer below this weight'),
 ('risk_contrib_cap',  0.40,  'Flag any asset contributing more than this share of portfolio variance'),
 ('corr_window',       60,    'Rolling-correlation window (trading days); the view frame is fixed at 60'),
 ('corr_spike',        0.25,  'Flag when 60d correlation to benchmark exceeds full-window correlation by this much'),
 -- rebalancing / attribution / alerts / data quality
 ('drift_band',        0.05,  'If ANY asset class drifts from target by more than this, the whole portfolio is rebalanced'),
 ('attr_days',         63,    'Performance-attribution window (trading days, ~1 quarter)'),
 ('alert_score_jump',  8,     'Raise an alert when the risk score rises by at least this many points between snapshots'),
 ('alert_extreme',     60,    'Raise an alert when the risk score crosses above this level'),
 ('alert_band_buffer', 2,     'Band-change alerts need at least this many points of movement (debounce around band edges)'),
 ('max_abs_return',    0.30,  'Data-quality: flag any single-day move larger than this'),
 ('limit_warn',        0.80,  'Limit utilisation above this (but not breached) = WARN');

-- Optional historical "as of" date. NULL = latest prices. Used for back-testing and risk snapshots.
CREATE TABLE engine_state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    as_of_date  TEXT
);
INSERT INTO engine_state (id, as_of_date) VALUES (1, NULL);

-- ---------------------------------------------------------------------
-- Risk history + alerts (filled by snapshots; alerts raised by trigger)
-- ---------------------------------------------------------------------
CREATE TABLE risk_snapshots (
    snapshot_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of_date     TEXT    NOT NULL,
    portfolio_id   INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
    total_value    REAL,
    vol_ann        REAL,
    var95          REAL,
    cvar95         REAL,
    max_drawdown   REAL,
    risk_score     REAL    NOT NULL,
    risk_band      TEXT    NOT NULL,
    UNIQUE (as_of_date, portfolio_id)
);

CREATE TABLE risk_alerts (
    alert_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of_date     TEXT    NOT NULL,
    portfolio_id   INTEGER NOT NULL,
    alert_type     TEXT    NOT NULL,
    severity       TEXT    NOT NULL,
    message        TEXT    NOT NULL
);
