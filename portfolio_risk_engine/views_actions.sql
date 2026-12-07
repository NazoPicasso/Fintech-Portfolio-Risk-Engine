-- =====================================================================
-- Fintech Portfolio Risk Engine : decision-support views
--   flags -> limits -> stress tests -> attribution -> diversifier ideas
--   -> rebalancing -> risk-parity benchmark -> data quality -> executive summary
-- =====================================================================
DROP VIEW IF EXISTS v_executive_summary;
DROP VIEW IF EXISTS v_risk_trend;
DROP VIEW IF EXISTS v_data_quality;
DROP VIEW IF EXISTS v_riskparity_compare;
DROP VIEW IF EXISTS v_riskparity_weights;
DROP VIEW IF EXISTS v_rebalance_assets;
DROP VIEW IF EXISTS v_rebalance_class;
DROP VIEW IF EXISTS v_open_pick;
DROP VIEW IF EXISTS v_diversifiers;
DROP VIEW IF EXISTS v_portfolio_asset_corr;
DROP VIEW IF EXISTS v_attribution;
DROP VIEW IF EXISTS v_stress_worst;
DROP VIEW IF EXISTS v_stress_summary;
DROP VIEW IF EXISTS v_stress_detail;
DROP VIEW IF EXISTS v_limit_breaches;
DROP VIEW IF EXISTS v_diversification_flags;

-- 1. Diversification gap detector --------------------------------------------------------------
CREATE VIEW v_diversification_flags AS
WITH cfg AS (SELECT key, value FROM risk_config)
SELECT portfolio_id, 'HIGH' AS severity, 'Single-asset concentration' AS flag,
       ticker || ' is ' || ROUND(weight * 100, 1) || '% of the portfolio' AS detail
FROM v_positions
WHERE asset_class <> 'Cash' AND weight > (SELECT value FROM cfg WHERE key='single_asset_cap')
UNION ALL
SELECT portfolio_id, 'HIGH', 'Crypto overweight',
       'Crypto is ' || ROUND(actual_weight * 100, 1) || '% (cap ' ||
       ROUND((SELECT value FROM cfg WHERE key='crypto_cap') * 100) || '%)'
FROM v_class_allocation
WHERE asset_class = 'Crypto' AND actual_weight > (SELECT value FROM cfg WHERE key='crypto_cap')
UNION ALL
SELECT portfolio_id, 'MEDIUM', 'Sector concentration',
       sector || ' is ' || ROUND(weight * 100, 1) || '% of the portfolio (cap ' ||
       ROUND((SELECT value FROM cfg WHERE key='sector_cap') * 100) || '%)'
FROM v_sector_exposure
WHERE asset_class = 'Stock' AND weight > (SELECT value FROM cfg WHERE key='sector_cap')
UNION ALL
SELECT portfolio_id, 'MEDIUM', 'Correlated holdings',
       'Weighted avg pairwise correlation is ' || ROUND(avg_corr, 2) ||
       ' (flag above ' || (SELECT value FROM cfg WHERE key='corr_flag') || ')'
FROM v_avg_correlation
WHERE avg_corr > (SELECT value FROM cfg WHERE key='corr_flag')
UNION ALL
SELECT portfolio_id, 'MEDIUM', 'Low effective diversification',
       'Effective number of holdings is ' || ROUND(effective_n, 2) || ' (min ' ||
       (SELECT value FROM cfg WHERE key='min_effective_n') || ')'
FROM v_concentration
WHERE effective_n < (SELECT value FROM cfg WHERE key='min_effective_n')
UNION ALL
SELECT portfolio_id, 'MEDIUM', 'Risk concentration',
       ticker || ' drives ' || ROUND(risk_share * 100, 1) || '% of portfolio variance on only ' ||
       ROUND(weight * 100, 1) || '% of capital'
FROM v_risk_contribution
WHERE asset_class <> 'Cash' AND risk_share > (SELECT value FROM cfg WHERE key='risk_contrib_cap')
UNION ALL
SELECT p.portfolio_id, 'MEDIUM', 'Correlation regime shift',
       GROUP_CONCAT(p.ticker, ', ') || ': 60d correlation to the benchmark is up to ' ||
       ROUND(MAX(r.delta), 2) || ' above its full-window level'
FROM v_positions p
JOIN v_corr_regime r ON r.asset_id = p.asset_id
WHERE p.asset_class <> 'Cash' AND p.weight > 0.05
  AND r.delta > (SELECT value FROM cfg WHERE key='corr_spike')
GROUP BY p.portfolio_id
UNION ALL
SELECT portfolio_id, 'MEDIUM', 'Missing asset class',
       asset_class || ' has a ' || ROUND(target_weight * 100) || '% target but 0% held'
FROM v_class_allocation
WHERE actual_weight = 0 AND target_weight > 0
UNION ALL
SELECT portfolio_id, 'LOW', 'Thin cash buffer',
       'Cash is ' || ROUND(actual_weight * 100, 1) || '% (floor ' ||
       ROUND((SELECT value FROM cfg WHERE key='cash_floor') * 100) || '%)'
FROM v_class_allocation
WHERE asset_class = 'Cash' AND actual_weight > 0
  AND actual_weight < (SELECT value FROM cfg WHERE key='cash_floor');

-- 2. Risk mandate / limit monitoring ----------------------------------------------------------------
CREATE VIEW v_limit_breaches AS
WITH d AS MATERIALIZED (          -- evaluate the (expensive) dashboard once, not once per metric
    SELECT portfolio_id, vol_model, risk_score, var95, -max_drawdown AS drawdown
    FROM v_portfolio_dashboard
),
m AS (
    SELECT d.portfolio_id, 'Volatility'   AS metric, d.vol_model   AS actual, l.max_vol        AS limit_value FROM d JOIN portfolio_limits l USING (portfolio_id)
    UNION ALL
    SELECT d.portfolio_id, 'Risk score',             d.risk_score,            l.max_risk_score              FROM d JOIN portfolio_limits l USING (portfolio_id)
    UNION ALL
    SELECT d.portfolio_id, 'VaR 95% (1d)',           d.var95,                 l.max_var95                   FROM d JOIN portfolio_limits l USING (portfolio_id)
    UNION ALL
    SELECT d.portfolio_id, 'Max drawdown',           d.drawdown,              l.max_drawdown                FROM d JOIN portfolio_limits l USING (portfolio_id)
)
SELECT portfolio_id, metric, actual, limit_value, actual / limit_value AS utilisation,
       CASE WHEN actual / limit_value > 1 THEN 'BREACH'
            WHEN actual / limit_value >= (SELECT value FROM risk_config WHERE key = 'limit_warn') THEN 'WARN'
            ELSE 'OK' END AS status
FROM m;

-- 3. Scenario stress tests -------------------------------------------------------------------------------
CREATE VIEW v_stress_detail AS
SELECT p.portfolio_id, s.scenario_id, s.name AS scenario, p.ticker, p.asset_class, p.mkt_value,
       COALESCE(
         (SELECT shock FROM scenario_shocks k WHERE k.scenario_id = s.scenario_id AND k.level = 'asset'  AND k.key = p.ticker),
         (SELECT shock FROM scenario_shocks k WHERE k.scenario_id = s.scenario_id AND k.level = 'sector' AND k.key = p.sector),
         (SELECT shock FROM scenario_shocks k WHERE k.scenario_id = s.scenario_id AND k.level = 'class'  AND k.key = p.asset_class),
         0.0) AS shock
FROM v_positions p CROSS JOIN scenarios s;

CREATE VIEW v_stress_summary AS
SELECT portfolio_id, scenario_id, scenario,
       SUM(mkt_value)                        AS value_before,
       SUM(mkt_value * shock)                AS pnl,
       SUM(mkt_value * shock) / SUM(mkt_value) AS pnl_pct,
       SUM(mkt_value * (1 + shock))          AS value_after
FROM v_stress_detail
GROUP BY portfolio_id, scenario_id, scenario;

CREATE VIEW v_stress_worst AS
SELECT portfolio_id, scenario, pnl, pnl_pct FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY portfolio_id ORDER BY pnl) AS rk FROM v_stress_summary
) WHERE rk = 1;

-- 4. Performance attribution (current holdings over the last `attr_days` trading days) -----------------------
CREATE VIEW v_attribution AS
WITH start AS (
    SELECT price_date FROM v_calendar
    WHERE rn = (SELECT as_of_rn FROM v_as_of) - (SELECT value FROM risk_config WHERE key = 'attr_days')
)
SELECT v.portfolio_id, v.ticker, v.asset_class, v.quantity,
       p0.close AS start_price, v.price AS end_price,
       v.price / p0.close - 1                         AS asset_return,
       v.quantity * (v.price - p0.close)              AS pnl,
       v.quantity * (v.price - p0.close)
         / SUM(v.quantity * p0.close) OVER (PARTITION BY v.portfolio_id) AS contribution
FROM v_positions v
JOIN prices p0 ON p0.asset_id = v.asset_id AND p0.price_date = (SELECT price_date FROM start);

-- 5. Diversifier ideas: correlation of every asset to each portfolio's own return series -------------------
CREATE VIEW v_portfolio_asset_corr AS
SELECT portfolio_id, asset_id,
       (n * sxy - sx * sy) / NULLIF(SQRT((n * sxx - sx * sx) * (n * syy - sy * sy)), 0) AS corr_to_portfolio
FROM (
    SELECT pr.portfolio_id, r.asset_id, COUNT(*) AS n,
           SUM(pr.ret) AS sx, SUM(r.ret) AS sy, SUM(pr.ret * r.ret) AS sxy,
           SUM(pr.ret * pr.ret) AS sxx, SUM(r.ret * r.ret) AS syy
    FROM v_portfolio_returns pr
    JOIN v_returns r ON r.price_date = pr.price_date
    GROUP BY pr.portfolio_id, r.asset_id
);

-- Top-3 lowest-correlation assets the portfolio does not already hold (cash and benchmark excluded)
CREATE VIEW v_diversifiers AS
SELECT portfolio_id, rk, ticker, asset_class, corr_to_portfolio, asset_vol FROM (
    SELECT pc.portfolio_id, a.ticker, a.asset_class, pc.corr_to_portfolio,
           SQRT(c.cov_ann) AS asset_vol,
           ROW_NUMBER() OVER (PARTITION BY pc.portfolio_id ORDER BY pc.corr_to_portfolio) AS rk
    FROM v_portfolio_asset_corr pc
    JOIN assets a     ON a.asset_id = pc.asset_id
    JOIN v_cov_full c ON c.a_id = pc.asset_id AND c.b_id = pc.asset_id
    WHERE a.is_benchmark = 0 AND a.asset_class <> 'Cash'
      AND NOT EXISTS (SELECT 1 FROM holdings h WHERE h.portfolio_id = pc.portfolio_id AND h.asset_id = pc.asset_id)
      AND pc.corr_to_portfolio IS NOT NULL
) WHERE rk <= 3;

-- Where a class has a target but no holding, pick its least-correlated asset to open the position
CREATE VIEW v_open_pick AS
SELECT portfolio_id, asset_class, asset_id, ticker, price FROM (
    SELECT ca.portfolio_id, ca.asset_class, a.asset_id, a.ticker, lp.price,
           ROW_NUMBER() OVER (PARTITION BY ca.portfolio_id, ca.asset_class
                              ORDER BY COALESCE(pc.corr_to_portfolio, 0), a.ticker) AS rk
    FROM v_class_allocation ca
    JOIN assets a          ON a.asset_class = ca.asset_class AND a.is_benchmark = 0
    JOIN v_latest_price lp ON lp.asset_id = a.asset_id
    LEFT JOIN v_portfolio_asset_corr pc ON pc.portfolio_id = ca.portfolio_id AND pc.asset_id = a.asset_id
    WHERE ca.actual_weight = 0 AND ca.target_weight > 0
) WHERE rk = 1;

-- 6. Rebalancing ----------------------------------------------------------------------------------------------
-- Trigger-based: if ANY class is outside the drift band the whole portfolio is brought back to target.
-- trade_amount > 0 = BUY, < 0 = SELL (portfolio currency).
CREATE VIEW v_rebalance_class AS
WITH base AS (
    SELECT ca.portfolio_id, ca.asset_class, ca.display_order, ca.actual_weight, ca.target_weight, ca.drift,
           (ca.target_weight - ca.actual_weight) * pv.total_value AS trade_amount,
           MAX(ABS(ca.drift)) OVER (PARTITION BY ca.portfolio_id)
             > (SELECT value FROM risk_config WHERE key = 'drift_band') AS breached
    FROM v_class_allocation ca
    JOIN v_portfolio_value pv ON pv.portfolio_id = ca.portfolio_id
)
SELECT portfolio_id, asset_class, display_order, actual_weight, target_weight, drift, trade_amount,
       CASE
         WHEN NOT breached OR ABS(drift) < 0.001 THEN 'HOLD'
         WHEN drift > 0 THEN 'SELL'
         ELSE 'BUY'
       END AS action
FROM base;

-- Asset level: class trades split pro-rata across existing holdings; classes with no holding open
-- a new position in the least-correlated asset of that class.
CREATE VIEW v_rebalance_assets AS
SELECT rc.portfolio_id, rc.asset_class, v.asset_id, v.ticker, rc.action,
       rc.trade_amount * v.mkt_value / SUM(v.mkt_value) OVER (PARTITION BY rc.portfolio_id, rc.asset_class) AS trade_amount,
       rc.trade_amount * v.mkt_value / SUM(v.mkt_value) OVER (PARTITION BY rc.portfolio_id, rc.asset_class) / v.price AS trade_units,
       v.price,
       'pro-rata across existing holdings' AS note
FROM v_rebalance_class rc
JOIN v_positions v ON v.portfolio_id = rc.portfolio_id AND v.asset_class = rc.asset_class
WHERE rc.action <> 'HOLD'
UNION ALL
SELECT rc.portfolio_id, rc.asset_class, op.asset_id, op.ticker, rc.action,
       rc.trade_amount, rc.trade_amount / op.price, op.price,
       'new position: lowest correlation to the portfolio in this class'
FROM v_rebalance_class rc
JOIN v_open_pick op ON op.portfolio_id = rc.portfolio_id AND op.asset_class = rc.asset_class
WHERE rc.action <> 'HOLD';

-- 7. Naive risk-parity (inverse-volatility) benchmark ------------------------------------------------------------
--    Same cash weight and same non-cash share as today, but non-cash holdings weighted by 1/volatility.
CREATE VIEW v_riskparity_weights AS
SELECT p.portfolio_id, p.asset_id, p.ticker, p.weight AS current_weight,
       (1.0 / SQRT(c.cov_ann)) / SUM(1.0 / SQRT(c.cov_ann)) OVER (PARTITION BY p.portfolio_id) * cn.risky_share AS rp_weight
FROM v_positions p
JOIN v_cov_full c ON c.a_id = p.asset_id AND c.b_id = p.asset_id
JOIN v_concentration cn ON cn.portfolio_id = p.portfolio_id
WHERE p.asset_class <> 'Cash'
UNION ALL
SELECT portfolio_id, asset_id, ticker, weight, weight
FROM v_positions WHERE asset_class = 'Cash';

CREATE VIEW v_riskparity_compare AS
SELECT a.portfolio_id,
       pv.vol_ann                                  AS current_vol,
       SQRT(SUM(a.rp_weight * b.rp_weight * c.cov_ann)) AS riskparity_vol
FROM v_riskparity_weights a
JOIN v_riskparity_weights b ON b.portfolio_id = a.portfolio_id
JOIN v_cov_full c ON c.a_id = a.asset_id AND c.b_id = b.asset_id
JOIN v_portfolio_vol pv ON pv.portfolio_id = a.portfolio_id
GROUP BY a.portfolio_id;

-- 8. Data-quality checks (zero rows = clean) ------------------------------------------------------------------------
CREATE VIEW v_data_quality AS
SELECT 'NO_PRICE' AS check_name, 'HIGH' AS severity, a.ticker AS object,
       'Held in portfolio ' || h.portfolio_id || ' but no price on or before the as-of date' AS detail
FROM holdings h JOIN assets a ON a.asset_id = h.asset_id
WHERE NOT EXISTS (SELECT 1 FROM v_latest_price lp WHERE lp.asset_id = h.asset_id)
UNION ALL
SELECT 'STALE_PRICE', 'MEDIUM', a.ticker,
       'Last price ' || lp.price_date || ' is older than the as-of date ' || ao.as_of_date
FROM v_latest_price lp
JOIN assets a ON a.asset_id = lp.asset_id
CROSS JOIN v_as_of ao
WHERE lp.price_date < ao.as_of_date
  AND (a.is_benchmark = 1 OR EXISTS (SELECT 1 FROM holdings h WHERE h.asset_id = a.asset_id))
UNION ALL
SELECT 'MISSING_PRICES', 'MEDIUM', a.ticker,
       ((SELECT COUNT(*) FROM v_window_dates) - COALESCE(x.n, 0)) || ' dates in the window have no price'
FROM assets a
LEFT JOIN (SELECT p.asset_id, COUNT(*) AS n
           FROM prices p JOIN v_window_dates w ON w.price_date = p.price_date
           GROUP BY p.asset_id) x ON x.asset_id = a.asset_id
WHERE (a.is_benchmark = 1 OR EXISTS (SELECT 1 FROM holdings h WHERE h.asset_id = a.asset_id))
  AND COALESCE(x.n, 0) < (SELECT COUNT(*) FROM v_window_dates)
UNION ALL
SELECT 'EXTREME_RETURN', 'MEDIUM', a.ticker,
       'Move of ' || ROUND(r.ret * 100, 1) || '% on ' || r.price_date || ' exceeds the sanity limit'
FROM v_returns r JOIN assets a ON a.asset_id = r.asset_id
WHERE ABS(r.ret) > (SELECT value FROM risk_config WHERE key = 'max_abs_return')
UNION ALL
SELECT 'TARGET_SUM', 'HIGH', p.name,
       'Target weights sum to ' || ROUND(SUM(t.target_weight), 4) || ', expected 1.0'
FROM portfolios p JOIN target_allocations t ON t.portfolio_id = p.portfolio_id
GROUP BY p.portfolio_id, p.name
HAVING ABS(SUM(t.target_weight) - 1.0) > 0.000001
UNION ALL
SELECT 'EMPTY_PORTFOLIO', 'HIGH', p.name, 'Portfolio has no holdings'
FROM portfolios p
WHERE NOT EXISTS (SELECT 1 FROM holdings h WHERE h.portfolio_id = p.portfolio_id)
UNION ALL
SELECT 'LOW_HISTORY', 'HIGH', 'window',
       'Only ' || ((SELECT COUNT(*) FROM v_window_dates) - 1) || ' return observations (min ' ||
       CAST((SELECT value FROM risk_config WHERE key = 'min_history') AS INT) || ')'
WHERE (SELECT COUNT(*) FROM v_window_dates) - 1 < (SELECT value FROM risk_config WHERE key = 'min_history');

-- 9. Risk-score history (filled by snapshots) --------------------------------------------------------------------------
CREATE VIEW v_risk_trend AS
SELECT portfolio_id, as_of_date, risk_score, risk_band,
       risk_score - LAG(risk_score) OVER (PARTITION BY portfolio_id ORDER BY as_of_date) AS change
FROM risk_snapshots;

-- 10. One-screen summary: what needs attention? ---------------------------------------------------------------------------
CREATE VIEW v_executive_summary AS
SELECT d.portfolio_id, d.name, d.total_value, d.risk_score, d.risk_band,
       (SELECT COUNT(*) FROM v_diversification_flags f WHERE f.portfolio_id = d.portfolio_id AND f.severity = 'HIGH')   AS high_flags,
       (SELECT COUNT(*) FROM v_diversification_flags f WHERE f.portfolio_id = d.portfolio_id)                           AS total_flags,
       (SELECT COUNT(*) FROM v_limit_breaches l WHERE l.portfolio_id = d.portfolio_id AND l.status = 'BREACH')          AS limit_breaches,
       (SELECT COUNT(*) FROM v_limit_breaches l WHERE l.portfolio_id = d.portfolio_id AND l.status = 'WARN')            AS limit_warnings,
       CASE WHEN EXISTS (SELECT 1 FROM v_rebalance_class rc WHERE rc.portfolio_id = d.portfolio_id AND rc.action <> 'HOLD')
            THEN 'YES' ELSE 'NO' END                                                                                    AS needs_rebalance,
       w.scenario AS worst_scenario, w.pnl_pct AS worst_scenario_pnl_pct
FROM v_portfolio_dashboard d
JOIN v_stress_worst w ON w.portfolio_id = d.portfolio_id;
