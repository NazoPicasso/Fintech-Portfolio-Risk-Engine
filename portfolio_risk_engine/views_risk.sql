-- =====================================================================
-- Fintech Portfolio Risk Engine : risk analytics views
--   history/returns -> performance & drawdown -> VaR/CVaR -> volatility (full covariance)
--   -> concentration / correlation / risk contribution -> beta -> Risk Exposure Score
-- =====================================================================
DROP VIEW IF EXISTS v_portfolio_dashboard;
DROP VIEW IF EXISTS v_corr_regime;
DROP VIEW IF EXISTS v_rolling_corr;
DROP VIEW IF EXISTS v_risk_score;
DROP VIEW IF EXISTS v_portfolio_beta;
DROP VIEW IF EXISTS v_sector_exposure;
DROP VIEW IF EXISTS v_risk_contribution;
DROP VIEW IF EXISTS v_avg_correlation;
DROP VIEW IF EXISTS v_concentration;
DROP VIEW IF EXISTS v_portfolio_vol;
DROP VIEW IF EXISTS v_portfolio_tail;
DROP VIEW IF EXISTS v_portfolio_perf;
DROP VIEW IF EXISTS v_portfolio_drawdown;
DROP VIEW IF EXISTS v_portfolio_returns;
DROP VIEW IF EXISTS v_portfolio_history;

-- 1. Portfolio value history: CURRENT holdings applied to the window's prices ("what if I had held
--    this book all along"). Weights drift naturally (buy-and-hold). -----------------------------
CREATE VIEW v_portfolio_history AS
SELECT h.portfolio_id, w.price_date, SUM(h.quantity * p.close) AS value
FROM holdings h
JOIN prices p ON p.asset_id = h.asset_id
JOIN v_window_dates w ON w.price_date = p.price_date
GROUP BY h.portfolio_id, w.price_date;

CREATE VIEW v_portfolio_returns AS
SELECT portfolio_id, price_date, ret
FROM (
    SELECT portfolio_id, price_date,
           value * 1.0 / LAG(value) OVER (PARTITION BY portfolio_id ORDER BY price_date) - 1 AS ret
    FROM v_portfolio_history
)
WHERE ret IS NOT NULL;

CREATE VIEW v_portfolio_drawdown AS
SELECT portfolio_id, price_date, value,
       value * 1.0 / MAX(value) OVER (PARTITION BY portfolio_id ORDER BY price_date
                                      ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) - 1 AS drawdown
FROM v_portfolio_history;

-- 2. Realised performance statistics ----------------------------------------------------------
CREATE VIEW v_portfolio_perf AS
WITH s AS (
    SELECT portfolio_id, COUNT(*) AS n, AVG(ret) AS mu, AVG(ret * ret) AS m2,
           SUM(CASE WHEN ret < 0 THEN ret * ret ELSE 0 END) AS dn2,
           MIN(ret) AS worst_day, MAX(ret) AS best_day
    FROM v_portfolio_returns GROUP BY portfolio_id
),
ends AS (
    SELECT DISTINCT portfolio_id,
           FIRST_VALUE(value) OVER (PARTITION BY portfolio_id ORDER BY price_date)      AS v0,
           FIRST_VALUE(value) OVER (PARTITION BY portfolio_id ORDER BY price_date DESC) AS v1
    FROM v_portfolio_history
),
dd AS (
    SELECT portfolio_id, MIN(drawdown) AS max_drawdown FROM v_portfolio_drawdown GROUP BY portfolio_id
),
cur AS (
    SELECT DISTINCT portfolio_id,
           FIRST_VALUE(drawdown) OVER (PARTITION BY portfolio_id ORDER BY price_date DESC) AS current_drawdown
    FROM v_portfolio_drawdown
),
k AS (
    SELECT (SELECT value FROM risk_config WHERE key = 'trading_days') AS td,
           (SELECT value FROM risk_config WHERE key = 'rf_rate')      AS rf
)
SELECT s.portfolio_id, s.n AS n_obs,
       POWER(e.v1 / e.v0, k.td / s.n) - 1                                      AS ann_return,
       SQRT((s.m2 - s.mu * s.mu) * s.n / (s.n - 1)) * SQRT(k.td)               AS ann_vol_hist,
       (POWER(e.v1 / e.v0, k.td / s.n) - 1 - k.rf)
         / (SQRT((s.m2 - s.mu * s.mu) * s.n / (s.n - 1)) * SQRT(k.td))         AS sharpe,
       (POWER(e.v1 / e.v0, k.td / s.n) - 1 - k.rf)
         / NULLIF(SQRT(s.dn2 / s.n) * SQRT(k.td), 0)                           AS sortino,
       dd.max_drawdown, cur.current_drawdown, s.worst_day, s.best_day
FROM s JOIN ends e USING (portfolio_id) JOIN dd USING (portfolio_id) JOIN cur USING (portfolio_id), k;

-- 3. Value-at-Risk / Expected Shortfall (1-day, historical simulation) ---------------------------
--    VaR(c) = loss at the k-th worst day, k = floor(n * (1-c));  CVaR = mean loss of the k worst days.
--    Parametric VaR (normal) is shown alongside for comparison.
CREATE VIEW v_portfolio_tail AS
WITH r AS (
    SELECT portfolio_id, ret,
           ROW_NUMBER() OVER (PARTITION BY portfolio_id ORDER BY ret) AS rk,
           COUNT(*)     OVER (PARTITION BY portfolio_id)              AS n
    FROM v_portfolio_returns
),
k AS (
    SELECT portfolio_id, ret, rk, n,
           MAX(1, CAST(n * 0.05 AS INT)) AS k95,
           MAX(1, CAST(n * 0.01 AS INT)) AS k99
    FROM r
)
SELECT portfolio_id, MAX(n) AS n_obs,
       -MAX(CASE WHEN rk = k95 THEN ret END)  AS var95,
       -AVG(CASE WHEN rk <= k95 THEN ret END) AS cvar95,
       -MAX(CASE WHEN rk = k99 THEN ret END)  AS var99,
       -AVG(CASE WHEN rk <= k99 THEN ret END) AS cvar99
FROM k GROUP BY portfolio_id;

-- 4. Portfolio volatility from the full covariance matrix (w' Σ w) -------------------------------
CREATE VIEW v_portfolio_vol AS
SELECT pa.portfolio_id,
       SUM(pa.weight * pb.weight * c.cov_ann)       AS variance_ann,
       SQRT(SUM(pa.weight * pb.weight * c.cov_ann)) AS vol_ann,
       1.6449 * SQRT(SUM(pa.weight * pb.weight * c.cov_ann))
              / SQRT((SELECT value FROM risk_config WHERE key = 'trading_days')) AS param_var95
FROM v_positions pa
JOIN v_positions pb ON pb.portfolio_id = pa.portfolio_id
JOIN v_cov_full c   ON c.a_id = pa.asset_id AND c.b_id = pb.asset_id
GROUP BY pa.portfolio_id;

-- 5. Concentration of the non-cash sleeve: HHI and effective number of holdings ---------------------
CREATE VIEW v_concentration AS
WITH risky AS (
    SELECT portfolio_id, asset_id, weight,
           weight / SUM(weight) OVER (PARTITION BY portfolio_id) AS rel_weight
    FROM v_positions WHERE asset_class <> 'Cash'
)
SELECT portfolio_id,
       SUM(weight)                        AS risky_share,
       SUM(rel_weight * rel_weight)       AS hhi,
       1.0 / SUM(rel_weight * rel_weight) AS effective_n,
       MAX(weight)                        AS top_weight
FROM risky GROUP BY portfolio_id;

-- Weighted average pairwise correlation of non-cash holdings
CREATE VIEW v_avg_correlation AS
SELECT pa.portfolio_id,
       SUM(pa.weight * pb.weight * c.corr) / SUM(pa.weight * pb.weight) AS avg_corr
FROM v_positions pa
JOIN v_positions pb ON pb.portfolio_id = pa.portfolio_id AND pa.asset_id < pb.asset_id
JOIN v_cov_full c   ON c.a_id = pa.asset_id AND c.b_id = pb.asset_id
WHERE pa.asset_class <> 'Cash' AND pb.asset_class <> 'Cash'
GROUP BY pa.portfolio_id;

-- Each asset's share of total portfolio variance (hidden-risk detector)
CREATE VIEW v_risk_contribution AS
SELECT pa.portfolio_id, pa.asset_id, pa.ticker, pa.asset_class,
       pa.weight,
       pa.weight * SUM(pb.weight * c.cov_ann) / pv.variance_ann AS risk_share
FROM v_positions pa
JOIN v_positions pb ON pb.portfolio_id = pa.portfolio_id
JOIN v_cov_full c   ON c.a_id = pa.asset_id AND c.b_id = pb.asset_id
JOIN v_portfolio_vol pv ON pv.portfolio_id = pa.portfolio_id
GROUP BY pa.portfolio_id, pa.asset_id;

-- Weight by asset class and sector (non-cash)
CREATE VIEW v_sector_exposure AS
SELECT portfolio_id, asset_class, sector, SUM(weight) AS weight
FROM v_positions
WHERE asset_class <> 'Cash'
GROUP BY portfolio_id, asset_class, sector;

-- 6. Beta and correlation to the benchmark index ---------------------------------------------------
CREATE VIEW v_portfolio_beta AS
WITH b AS (SELECT asset_id FROM assets WHERE is_benchmark = 1 LIMIT 1),
bv AS (SELECT cov_ann AS var_b FROM v_cov_full WHERE a_id = (SELECT asset_id FROM b) AND b_id = (SELECT asset_id FROM b))
SELECT pa.portfolio_id,
       SUM(pa.weight * c.cov_ann) / (SELECT var_b FROM bv)                       AS beta,
       SUM(pa.weight * c.cov_ann) / (pv.vol_ann * SQRT((SELECT var_b FROM bv)))  AS corr_to_benchmark
FROM v_positions pa
JOIN v_cov_full c ON c.a_id = pa.asset_id AND c.b_id = (SELECT asset_id FROM b)
JOIN v_portfolio_vol pv ON pv.portfolio_id = pa.portfolio_id
GROUP BY pa.portfolio_id;

-- 7. Risk Exposure Score (0-100) ---------------------------------------------------------------
--   vol_score  : portfolio volatility, `vol_cap` (40%) = 100
--   conc_score : 100 x HHI of non-cash holdings, scaled by the non-cash share of the book
--   corr_score : 100 x weighted average pairwise correlation, scaled by the non-cash share
--   tail_score : 1-day 95% CVaR, `cvar_cap` (5%) = 100
--   score      : weighted blend (w_vol / w_conc / w_corr / w_tail in risk_config)
CREATE VIEW v_risk_score AS
WITH cfg AS (
    SELECT
      (SELECT value FROM risk_config WHERE key='vol_cap')       AS vol_cap,
      (SELECT value FROM risk_config WHERE key='cvar_cap')      AS cvar_cap,
      (SELECT value FROM risk_config WHERE key='w_vol')         AS w_vol,
      (SELECT value FROM risk_config WHERE key='w_conc')        AS w_conc,
      (SELECT value FROM risk_config WHERE key='w_corr')        AS w_corr,
      (SELECT value FROM risk_config WHERE key='w_tail')        AS w_tail,
      (SELECT value FROM risk_config WHERE key='band_low_max')  AS b1,
      (SELECT value FROM risk_config WHERE key='band_mod_max')  AS b2,
      (SELECT value FROM risk_config WHERE key='band_high_max') AS b3
),
parts AS (
    SELECT p.portfolio_id, p.name, pv.total_value,
           vol.vol_ann, tl.var95, tl.cvar95, ac.avg_corr, c.effective_n, c.top_weight,
           MIN(100.0, 100.0 * vol.vol_ann / cfg.vol_cap)                AS vol_score,
           100.0 * c.hhi * c.risky_share                                AS conc_score,
           100.0 * MAX(0.0, COALESCE(ac.avg_corr, 0)) * c.risky_share   AS corr_score,
           MIN(100.0, 100.0 * tl.cvar95 / cfg.cvar_cap)                 AS tail_score,
           cfg.*
    FROM portfolios p
    CROSS JOIN cfg
    JOIN v_portfolio_value pv ON pv.portfolio_id = p.portfolio_id
    JOIN v_portfolio_vol vol  ON vol.portfolio_id = p.portfolio_id
    JOIN v_portfolio_tail tl  ON tl.portfolio_id  = p.portfolio_id
    JOIN v_concentration c    ON c.portfolio_id   = p.portfolio_id
    LEFT JOIN v_avg_correlation ac ON ac.portfolio_id = p.portfolio_id
),
scored AS (
    SELECT *, ROUND(w_vol * vol_score + w_conc * conc_score + w_corr * corr_score + w_tail * tail_score, 1) AS score
    FROM parts
)
SELECT portfolio_id, name, total_value, vol_ann, var95, cvar95, avg_corr, effective_n, top_weight,
       ROUND(vol_score, 1)  AS vol_score,
       ROUND(conc_score, 1) AS conc_score,
       ROUND(corr_score, 1) AS corr_score,
       ROUND(tail_score, 1) AS tail_score,
       score AS risk_score,
       CASE WHEN score < b1 THEN 'LOW' WHEN score < b2 THEN 'MODERATE' WHEN score < b3 THEN 'HIGH' ELSE 'EXTREME' END AS risk_band
FROM scored;

-- 8. Rolling 60-day correlation of every asset to the benchmark -----------------------------------------
--    (window frame is fixed at 60 observations; SQLite frames cannot be parameterised)
CREATE VIEW v_rolling_corr AS
WITH b AS (SELECT asset_id AS bid FROM assets WHERE is_benchmark = 1 LIMIT 1),
j AS (
    SELECT a.asset_id, a.price_date, a.ret AS x, r.ret AS y
    FROM v_returns a
    JOIN v_returns r ON r.price_date = a.price_date AND r.asset_id = (SELECT bid FROM b)
    WHERE a.asset_id <> (SELECT bid FROM b)
),
w AS (
    SELECT asset_id, price_date,
           COUNT(*) OVER win AS n, SUM(x) OVER win AS sx, SUM(y) OVER win AS sy,
           SUM(x * y) OVER win AS sxy, SUM(x * x) OVER win AS sxx, SUM(y * y) OVER win AS syy
    FROM j
    WINDOW win AS (PARTITION BY asset_id ORDER BY price_date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)
)
SELECT asset_id, price_date,
       (n * sxy - sx * sy) / NULLIF(SQRT((n * sxx - sx * sx) * (n * syy - sy * sy)), 0) AS roll_corr
FROM w WHERE n = 60;

-- Latest 60d correlation vs the full-window correlation: has the relationship shifted?
CREATE VIEW v_corr_regime AS
SELECT a.asset_id, a.ticker, a.asset_class,
       rc.roll_corr        AS corr_60d,
       c.corr              AS corr_full,
       rc.roll_corr - c.corr AS delta
FROM v_rolling_corr rc
JOIN assets a      ON a.asset_id = rc.asset_id
JOIN v_cov_full c  ON c.a_id = rc.asset_id AND c.b_id = (SELECT asset_id FROM assets WHERE is_benchmark = 1 LIMIT 1)
WHERE rc.price_date = (SELECT as_of_date FROM v_as_of);

-- 9. One-row-per-portfolio dashboard ------------------------------------------------------------------------
CREATE VIEW v_portfolio_dashboard AS
SELECT rs.portfolio_id, rs.name, rs.total_value,
       pf.ann_return, pf.ann_vol_hist, rs.vol_ann AS vol_model, pf.sharpe, pf.sortino,
       pf.max_drawdown, pf.current_drawdown,
       rs.var95, rs.cvar95, pv.param_var95,
       pb.beta, pb.corr_to_benchmark,
       rs.avg_corr, rs.effective_n,
       rs.risk_score, rs.risk_band
FROM v_risk_score rs
JOIN v_portfolio_perf pf ON pf.portfolio_id = rs.portfolio_id
JOIN v_portfolio_vol pv  ON pv.portfolio_id = rs.portfolio_id
JOIN v_portfolio_beta pb ON pb.portfolio_id = rs.portfolio_id;
