# Fintech Portfolio Risk Engine

A SQL-powered portfolio tracker and risk engine for diversified assets (**stocks, bonds, commodities, crypto, cash**).
It marks portfolios to the latest price, computes a **Risk Exposure Score (0-100)**, analyses cross-asset correlation and
allocation logic across **5 portfolio configurations**, surfaces diversification gaps, and produces **rebalancing recommendations**
that can be simulated before they are executed.

All analytics live in **SQL views** (SQLite 3.35+). Python only builds the database, drives the ledger, and handles what SQL is
awkward for (Monte Carlo, constrained optimisation, charts).

```bash
pip install -r requirements.txt     # numpy, scipy, matplotlib (core SQL engine needs only the stdlib)
python run_demo.py --fast           # core report in ~10 s
python run_demo.py --keep           # full report incl. snapshots, what-if, Monte Carlo, optimiser (~40 s)
python -m unittest discover -s tests -v   # 38 tests; SQL results are cross-checked against numpy
```

Open `sample_output/risk_report.html` to see the finished product without running anything.

---

## What it does

| Area | Features |
|---|---|
| **Risk score** | 0-100 score blending volatility (full covariance matrix), concentration (HHI), average correlation and tail risk (CVaR); LOW / MODERATE / HIGH / EXTREME bands; all weights and caps tunable in `risk_config` |
| **Correlation** | Full correlation matrix in pure SQL (no `CORR()` in SQLite); class-pair averages; **rolling 60-day correlation to a benchmark** and a **regime-shift detector** that flags diversification eroding under stress |
| **Tail risk** | Historical **VaR / CVaR** (95% / 99%), parametric VaR for comparison, max / current drawdown, Sharpe, Sortino, beta |
| **Hidden risk** | Per-asset **risk contribution** (e.g. BTC = 8% of capital but 30% of risk in Balanced Core) |
| **Diversification gaps** | Single-asset, sector, crypto, correlation, effective-N, risk-concentration, missing-class and thin-cash flags |
| **Mandates** | Per-portfolio limits on volatility, score, VaR and drawdown with OK / WARN / BREACH status |
| **Stress tests** | 6 scenarios (equity crash, crypto winter, tech sell-off, rate shock, inflation spike, rally) with asset > sector > class shock precedence |
| **Rebalancing** | Drift-band trigger, class and asset-level trades, **new positions chosen by lowest correlation to the portfolio**, and a **what-if simulator** that applies trades to a copy of the DB and shows before / after |
| **Ledger** | `transactions` table; **triggers** maintain holdings (weighted-average cost), book realised P&L and reject oversells |
| **History and alerts** | `as_of` date for back-testing, risk-score **snapshots**, and an **alert trigger** (band change, score spike, extreme risk) with debounce |
| **Attribution** | Quarterly P&L contribution by holding |
| **Diversifier ideas** | Lowest-correlation unheld assets per portfolio; inverse-volatility (risk-parity) benchmark |
| **Python extras** | Monte Carlo 1-year P&L distribution; constrained minimum-variance optimiser (scipy) |
| **Ops** | Data-quality checks (`v_data_quality`), CLI, HTML report with 9 charts, CSV export, unit tests, CI workflow |

## Project layout

```
schema.sql          tables, reference data (scenarios), risk_config thresholds
triggers.sql        ledger triggers (holdings, realised P&L, oversell guard) + snapshot alert triggers
seed_data.sql       generated: 12 assets + cash, ~2 years of prices, 5 portfolios, ledger, targets, limits
views_core.sql      as-of date, returns, covariance, positions, allocation
views_risk.sql      history, drawdown, VaR/CVaR, volatility, concentration, beta, risk score, rolling correlation
views_actions.sql   flags, limits, stress, attribution, diversifiers, rebalancing, risk-parity, data quality, summary
engine.py           build, ledger, snapshots, what-if, Monte Carlo, optimiser
report.py           text report            run_demo.py     one-shot demo
export_report.py    HTML + charts + CSV    risk_cli.py     command-line interface
generate_data.py    synthetic data generator (seeded)
tests/              38 tests              docs/METHODOLOGY.md   every formula and assumption
sample_output/      report.txt, risk_report.html, charts/, csv/
```

## CLI

```bash
python risk_cli.py init                              # build portfolio_risk.db
python risk_cli.py score                             # risk scores
python risk_cli.py whatif -p 5                       # simulate the recommended rebalance (copy of the DB)
python risk_cli.py rebalance -p 5 --apply            # execute it as ledger transactions
python risk_cli.py trade -p 3 -t BTC --side SELL --qty 0.02
python risk_cli.py backfill && python risk_cli.py alerts
python risk_cli.py montecarlo -p 4
python risk_cli.py optimize -p 4
python risk_cli.py export --out export               # HTML report + charts + CSVs
```

Or query the views directly:

```sql
SELECT name, risk_score, risk_band FROM v_risk_score ORDER BY risk_score DESC;
SELECT * FROM v_diversification_flags WHERE severity = 'HIGH';
SELECT scenario, pnl_pct FROM v_stress_summary WHERE portfolio_id = 4 ORDER BY pnl;
UPDATE engine_state SET as_of_date = '2026-09-30';   -- every view now reports as of that date
```

## Sample findings (synthetic data)

| Portfolio | Vol | Risk score | Band | Headline |
|---|---|---|---|---|
| Conservative Income | 5.8% | 13.0 | LOW | 3% in BTC still drives ~19% of variance |
| Balanced Core | 12.7% | 24.6 | MODERATE | On target; BTC is 8% of capital but 30% of risk |
| Growth Tilt | 19.4% | 39.8 | MODERATE | Technology 64% of the book; no bonds |
| Tech Concentrated | 18.7% | 41.7 | HIGH | NVDA 35% of capital, 52% of variance; 85% tech |
| Crypto Heavy | 51.5% | 74.2 | EXTREME | 75% crypto; four mandate breaches; worst case -54% in a crypto winter |

What the rebalancing what-if shows:
* **Tech Concentrated:** score 41.7 to 32.6 (HIGH to MODERATE), flags 8 to 2, breaches 1 to 0.
* **Crypto Heavy:** volatility 51.5% to 38.4%, breaches 4 to 2, but still EXTREME, so its *target* (55% crypto) is the real problem.
* **Growth Tilt:** rebalancing to target slightly **raises** volatility (19.4% to 20.0%) because its target holds *more* crypto than it does today.
  Rebalancing to a policy is not automatically risk-reducing; the engine makes that visible.
* **Correlation regime:** in the built-in stress episode, crypto's 60-day correlation to the benchmark rose about +0.3 above its full-period level.

## Design decisions

* **Logic in SQL, not Python.** Every number in the report is a query you can read, change and audit.
* **Full covariance matrix** for portfolio volatility instead of weighted averages, so diversification benefits are real.
* **Transactions drive holdings** through triggers, so average cost and realised P&L cannot drift out of sync.
* **As-of date in one row** (`engine_state`) makes every view time-travel, which powers snapshots and back-tests with no code duplication.
* **Debounced alerts** so a score hovering at a band edge does not flap.
* **Honest correctness checks.** Tests compare SQL correlation, covariance, volatility, VaR, CVaR, drawdown, Sharpe and beta to numpy to about 1e-9.

## Using your own data

1. Run `python risk_cli.py init`, or `engine.build(con, seed=False)` for an empty schema.
2. Fill `assets`, `portfolios`, `target_allocations`, `portfolio_limits`, and load daily closes into `prices` (same dates for all assets).
3. Record positions as `BUY` rows in `transactions`; the triggers build `holdings`.
4. `SELECT * FROM v_data_quality;` should return no rows. Then use any view.
Append new price rows on a schedule and every view updates; "real-time" means as fresh as your price feed.

## Limitations and next steps

* Sample prices are **simulated** (factor model, seed 42, with an injected stress episode). Tickers are illustrative.
* History applies **current** holdings to past prices, so it is a what-if, not a track record.
* Normality is assumed in parametric VaR, Monte Carlo and the optimiser; a single-window covariance estimate is noisy.
* Single currency, no fees / taxes / lot sizes, cash earns no interest, crypto shares the equity business-day calendar.
* A snapshot costs ~0.7 s because views recompute the covariance matrix per reference. For large universes, materialise it into a table.
* Ideas: market-data feed adapter, multi-currency, factor models, EWMA covariance, Postgres port, scheduled snapshots, a dashboard front-end.

*Educational project, not investment advice.*
