# Methodology

All statistics are computed in SQL views over a trailing window of `lookback_days` (252) daily returns ending at the
**as-of date** (latest price date unless `engine_state.as_of_date` is set). Parameters live in `risk_config`.

## 1. Returns, covariance, correlation
* Simple daily return `r_t = P_t / P_{t-1} - 1` (`v_returns`).
* Sample covariance via the sum-of-products identity (SQLite has no `CORR()`):
  `cov(a,b) = (Σ a·b − n·ā·b̄) / (n−1)`, annualised ×252 (`v_cov_pairs`, `v_cov_full`).
* `corr(a,b) = cov(a,b) / (σ_a σ_b)`; `NULL` for zero-variance assets (cash).

## 2. Positions
Market value = quantity × latest price on or before the as-of date; weight = value / portfolio value.
Holdings are maintained by triggers from the `transactions` ledger (weighted-average cost; realised P&L booked on sells).

## 3. Portfolio risk
* **Volatility** (`v_portfolio_vol`): `σ_p = √(wᵀ Σ w)` using the full covariance matrix.
* **Risk contribution** (`v_risk_contribution`): `RC_i = w_i · (Σw)_i / σ_p²`; shares sum to 100%.
* **Concentration**: HHI of non-cash weights (re-normalised); effective N = 1 / HHI.
* **Average correlation**: Σ w_a w_b ρ_ab / Σ w_a w_b over non-cash pairs.
* **Beta / correlation to benchmark**: `β = Σ w_i cov(i, B) / var(B)`.

## 4. History-based metrics
`v_portfolio_history` applies *current* holdings to the window's prices (buy-and-hold, weights drift).
It is a what-if series, **not a track record**. From it:
* **Max / current drawdown**: `value / running_max − 1`.
* **Annualised return**: `(V_end / V_start)^(252/n) − 1`; **Sharpe** = (return − rf) / σ_hist; **Sortino** uses downside deviation (target 0).
* **Historical VaR(c)**: loss on the k-th worst day, `k = max(1, ⌊n(1−c)⌋)`. **CVaR** = mean loss over the k worst days.
  Parametric VaR (`1.6449 · σ_p / √252`) is shown for comparison; a large gap signals fat tails.

## 5. Risk Exposure Score (0–100)
| Component | Definition | Weight |
|---|---|---|
| Volatility | `min(100, 100 · σ_p / 40%)` | 40% |
| Concentration | `100 · HHI · non-cash share` | 25% |
| Correlation | `100 · max(0, avg ρ) · non-cash share` | 15% |
| Tail risk | `min(100, 100 · CVaR95 / 5%)` | 20% |

Bands: LOW < 20 ≤ MODERATE < 40 ≤ HIGH < 60 ≤ EXTREME. Caps, weights and bands are judgement calls; change them in `risk_config`.
Concentration and correlation are scaled by the non-cash share so that a cash buffer reduces the score.

## 6. Diversification flags (`v_diversification_flags`)
Single-asset > 30%, equity sector > 50%, crypto > 20%, average correlation > 0.60, effective N < 4.5, any asset > 40% of variance,
**correlation regime shift** (60-day correlation to the benchmark ≥ 0.25 above its full-window level, for holdings > 5%),
missing asset class (target > 0, held = 0), cash < 4%.

## 7. Limits (`v_limit_breaches`)
Per-portfolio mandate on volatility, risk score, 1-day VaR95 and max drawdown. Utilisation = actual / limit;
`WARN` ≥ 80%, `BREACH` > 100%.

## 8. Stress tests
`scenario_shocks` holds price shocks at asset, sector or class level. Precedence is **asset > sector > class > 0**.
P&L = Σ market value × shock. Shocks are instantaneous and ignore second-order effects (liquidity, margin calls).

## 9. Attribution
For the last `attr_days` (63) trading days: `pnl_i = qty_i · (P_end − P_start)`, contribution = pnl / starting portfolio value.
Uses current quantities, so it is attribution of the *current* book, not of realised history.

## 10. Rebalancing
* **Trigger**: if *any* asset class drifts beyond `drift_band` (5 pts) from target, the whole portfolio returns to target
  (avoids selling in one class with nowhere for the proceeds to go).
* **Class trade** = (target − actual) × portfolio value. **Asset trades** split pro-rata across existing holdings of the class.
* **New positions** (class has a target but no holding): choose the asset in that class with the lowest correlation to the
  portfolio's own return series (`v_open_pick`). Fractional units are assumed; fees, taxes and lot sizes are ignored.
* `what_if_rebalance()` executes the trades on an in-memory **copy** and recomputes every metric.

## 11. Diversifier ideas and risk-parity benchmark
* `v_diversifiers`: the three unheld assets with the lowest correlation to the portfolio.
* `v_riskparity_compare`: volatility of an inverse-volatility allocation with the same cash weight and non-cash share.

## 12. Snapshots and alerts
`risk_snapshots` stores metrics per date (`engine.snapshot` / `backfill` set the as-of date temporarily). An `AFTER INSERT`
trigger compares each snapshot to the previous one and writes `risk_alerts`: `BAND_UP`, `BAND_DOWN` (both need ≥ 2 pts of
movement, so a score hovering at a band edge does not flap), `SCORE_SPIKE` (≥ 8 pts), `EXTREME_RISK` (crosses 60).

## 13. Monte Carlo and optimiser (Python)
* **Monte Carlo**: multivariate-normal log-returns from the engine covariance; every non-cash asset gets the same expected
  arithmetic return (risk-free rate), so the output shows the *shape* of risk, not a forecast. Volatility drag pushes the median below
  the mean for very volatile portfolios.
* **Minimum variance** (SLSQP): long-only, class weights within target ± 10 pts, each non-cash asset ≤ 30%.

## 14. Data quality (`v_data_quality`)
Holdings without a price, stale prices, gaps in the window, single-day moves > 30%, targets not summing to 1,
empty portfolios and insufficient history. No rows = clean.

## Known limitations
Normality is assumed in the parametric VaR, Monte Carlo and optimiser; covariance is a single-window estimate;
crypto and equities share one business-day calendar; cash earns no interest; single currency; sample prices are simulated.
