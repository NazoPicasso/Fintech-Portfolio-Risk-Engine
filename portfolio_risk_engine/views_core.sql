-- =====================================================================
-- Fintech Portfolio Risk Engine : core views
--   calendar / as-of -> prices -> returns -> covariance -> positions -> allocation
-- Every statistic is computed over the trailing `lookback_days` window ending at the
-- "as of" date (latest price date by default; override via engine_state.as_of_date).
-- =====================================================================
DROP VIEW IF EXISTS v_class_allocation;
DROP VIEW IF EXISTS v_portfolio_value;
DROP VIEW IF EXISTS v_positions;
DROP VIEW IF EXISTS v_cov_full;
DROP VIEW IF EXISTS v_cov_pairs;
DROP VIEW IF EXISTS v_returns;
DROP VIEW IF EXISTS v_latest_price;
DROP VIEW IF EXISTS v_window_dates;
DROP VIEW IF EXISTS v_as_of;
DROP VIEW IF EXISTS v_calendar;

-- 1. Trading calendar and the "as of" date --------------------------------
CREATE VIEW v_calendar AS
SELECT price_date, ROW_NUMBER() OVER (ORDER BY price_date) AS rn
FROM (SELECT DISTINCT price_date FROM prices);

CREATE VIEW v_as_of AS
SELECT price_date AS as_of_date, rn AS as_of_rn
FROM v_calendar
WHERE price_date = (
    SELECT MAX(price_date) FROM v_calendar
    WHERE price_date <= COALESCE((SELECT as_of_date FROM engine_state WHERE id = 1), '9999-12-31')
);

-- Dates in the analysis window: lookback_days + 1 prices => lookback_days returns
CREATE VIEW v_window_dates AS
SELECT c.price_date, c.rn
FROM v_calendar c, v_as_of a
WHERE c.rn BETWEEN a.as_of_rn - (SELECT value FROM risk_config WHERE key = 'lookback_days') AND a.as_of_rn;

-- 2. Latest price per asset (last available on or before the as-of date) ---
CREATE VIEW v_latest_price AS
SELECT p.asset_id, p.price_date AS price_date, p.close AS price
FROM prices p
WHERE p.price_date = (
    SELECT MAX(p2.price_date) FROM prices p2
    WHERE p2.asset_id = p.asset_id AND p2.price_date <= (SELECT as_of_date FROM v_as_of)
);

-- 3. Daily simple returns inside the window ---------------------------------
CREATE VIEW v_returns AS
SELECT asset_id, price_date, ret
FROM (
    SELECT p.asset_id, p.price_date,
           p.close * 1.0 / LAG(p.close) OVER (PARTITION BY p.asset_id ORDER BY p.price_date) - 1 AS ret
    FROM prices p
    JOIN v_window_dates w ON w.price_date = p.price_date
)
WHERE ret IS NOT NULL;

-- 4. Annualised covariance for every asset pair -----------------------------
--    (SQLite has no CORR(); sample covariance via the sum-of-products identity)
CREATE VIEW v_cov_pairs AS
SELECT a.asset_id AS a_id,
       b.asset_id AS b_id,
       COUNT(*)   AS n_obs,
       (SUM(a.ret * b.ret) - COUNT(*) * AVG(a.ret) * AVG(b.ret)) / (COUNT(*) - 1)
         * (SELECT value FROM risk_config WHERE key = 'trading_days') AS cov_ann
FROM v_returns a
JOIN v_returns b ON a.price_date = b.price_date AND a.asset_id <= b.asset_id
GROUP BY a.asset_id, b.asset_id;

-- Symmetric matrix with correlation attached (corr is NULL when an asset has zero variance, e.g. cash)
CREATE VIEW v_cov_full AS
WITH sym AS (
    SELECT a_id, b_id, cov_ann FROM v_cov_pairs
    UNION ALL
    SELECT b_id, a_id, cov_ann FROM v_cov_pairs WHERE a_id <> b_id
),
var AS (SELECT a_id AS asset_id, cov_ann AS var_ann FROM v_cov_pairs WHERE a_id = b_id)
SELECT s.a_id, s.b_id, s.cov_ann,
       s.cov_ann / NULLIF(SQRT(va.var_ann) * SQRT(vb.var_ann), 0) AS corr
FROM sym s
JOIN var va ON va.asset_id = s.a_id
JOIN var vb ON vb.asset_id = s.b_id;

-- 5. Positions: mark-to-market value, weight and unrealised P&L --------------
CREATE VIEW v_positions AS
SELECT h.portfolio_id,
       a.asset_id, a.ticker, a.asset_class, a.sector,
       h.quantity, h.avg_cost, lp.price, lp.price_date,
       h.quantity * lp.price                                   AS mkt_value,
       h.quantity * lp.price / SUM(h.quantity * lp.price) OVER (PARTITION BY h.portfolio_id) AS weight,
       h.quantity * (lp.price - h.avg_cost)                    AS unrealised_pnl,
       lp.price / h.avg_cost - 1                               AS pnl_pct
FROM holdings h
JOIN assets a          ON a.asset_id = h.asset_id
JOIN v_latest_price lp ON lp.asset_id = h.asset_id;

CREATE VIEW v_portfolio_value AS
SELECT p.portfolio_id, p.name,
       SUM(v.mkt_value)       AS total_value,
       SUM(v.unrealised_pnl)  AS unrealised_pnl,
       COALESCE((SELECT SUM(r.pnl) FROM realized_pnl r WHERE r.portfolio_id = p.portfolio_id), 0) AS realized_pnl
FROM portfolios p JOIN v_positions v USING (portfolio_id)
GROUP BY p.portfolio_id, p.name;

-- Actual vs target weight for every asset class (classes with no holding and no target show 0 / 0)
CREATE VIEW v_class_allocation AS
SELECT p.portfolio_id, ac.asset_class, ac.display_order,
       COALESCE(SUM(v.weight), 0)                          AS actual_weight,
       COALESCE(t.target_weight, 0)                        AS target_weight,
       COALESCE(SUM(v.weight), 0) - COALESCE(t.target_weight, 0) AS drift
FROM portfolios p
CROSS JOIN asset_classes ac
LEFT JOIN target_allocations t ON t.portfolio_id = p.portfolio_id AND t.asset_class = ac.asset_class
LEFT JOIN v_positions v        ON v.portfolio_id = p.portfolio_id AND v.asset_class = ac.asset_class
GROUP BY p.portfolio_id, ac.asset_class, ac.display_order, t.target_weight;
