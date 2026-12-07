"""
Python helpers around the SQL risk engine. All risk analytics live in the SQL views;
this module only builds the database, drives the ledger / snapshots, and adds the
things SQL is awkward for (Monte Carlo, constrained optimisation).
"""
import math
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
SQL_FILES = ["schema.sql", "triggers.sql", "seed_data.sql",
             "views_core.sql", "views_risk.sql", "views_actions.sql"]
DEFAULT_DB = os.path.join(HERE, "portfolio_risk.db")


# --------------------------------------------------------------------------- connection / build
def connect(path=":memory:"):
    """Open a connection; add SQRT/POWER shims if this SQLite build lacks math functions."""
    con = sqlite3.connect(path)
    for name, nargs, fn, probe in (
        ("SQRT", 1, lambda x: None if x is None or x < 0 else math.sqrt(x), "SELECT SQRT(4)"),
        ("POWER", 2, lambda x, y: None if x is None or y is None else math.pow(x, y), "SELECT POWER(2, 2)"),
    ):
        try:
            con.execute(probe)
        except sqlite3.OperationalError:
            con.create_function(name, nargs, fn)
    return con


def build(con, seed=True):
    """Create schema, triggers, (optionally) seed data and all views."""
    for f in SQL_FILES:
        if f == "seed_data.sql" and not seed:
            continue
        with open(os.path.join(HERE, f)) as fh:
            con.executescript(fh.read())
    con.commit()
    return con


def fetch(con, sql, params=()):
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return cols, cur.fetchall()


def records(con, sql, params=()):
    cols, rows = fetch(con, sql, params)
    return [dict(zip(cols, r)) for r in rows]


# --------------------------------------------------------------------------- as-of / snapshots
def get_as_of(con):
    return con.execute("SELECT as_of_date FROM v_as_of").fetchone()[0]


def set_as_of(con, date_str=None):
    """Point the whole engine at a historical date (None = latest prices)."""
    con.execute("UPDATE engine_state SET as_of_date = ? WHERE id = 1", (date_str,))


def snapshot(con, as_of=None):
    """Store today's (or a historical) risk metrics in risk_snapshots. Alerts fire via trigger."""
    prev = con.execute("SELECT as_of_date FROM engine_state WHERE id = 1").fetchone()[0]
    try:
        set_as_of(con, as_of)
        con.execute("""
            INSERT OR IGNORE INTO risk_snapshots
                (as_of_date, portfolio_id, total_value, vol_ann, var95, cvar95, max_drawdown, risk_score, risk_band)
            SELECT (SELECT as_of_date FROM v_as_of), portfolio_id, total_value, vol_model, var95, cvar95,
                   -max_drawdown, risk_score, risk_band
            FROM v_portfolio_dashboard ORDER BY portfolio_id""")
        return get_as_of(con)
    finally:
        set_as_of(con, prev)


def backfill(con, steps=26, every=5):
    """Create `steps` snapshots, `every` trading days apart, ending at the current as-of date."""
    lookback = int(con.execute("SELECT value FROM risk_config WHERE key='lookback_days'").fetchone()[0])
    last_rn = con.execute("SELECT as_of_rn FROM v_as_of").fetchone()[0]
    first_rn = max(lookback + 1, last_rn - steps * every)
    rns = list(range(last_rn, first_rn - 1, -every))[::-1]
    dates = [con.execute("SELECT price_date FROM v_calendar WHERE rn = ?", (rn,)).fetchone()[0] for rn in rns]
    for d in dates:
        snapshot(con, d)
    con.commit()
    return dates


# --------------------------------------------------------------------------- ledger / rebalancing
def add_trade(con, portfolio_id, ticker, side, quantity, price=None, trade_date=None, note=None):
    """Insert a transaction; triggers update holdings and realised P&L. Price defaults to the latest mark."""
    aid = con.execute("SELECT asset_id FROM assets WHERE ticker = ?", (ticker.upper(),)).fetchone()
    if not aid:
        raise ValueError(f"Unknown ticker {ticker}")
    if price is None:
        price = con.execute("SELECT price FROM v_latest_price WHERE asset_id = ?", (aid[0],)).fetchone()[0]
    trade_date = trade_date or get_as_of(con)
    con.execute("""INSERT INTO transactions (portfolio_id, asset_id, trade_date, side, quantity, price, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (portfolio_id, aid[0], trade_date, side.upper(), quantity, price, note))


def rebalance_trades(con, portfolio_id):
    return records(con, """SELECT ticker, asset_class, action, trade_amount, trade_units, price, note
                           FROM v_rebalance_assets WHERE portfolio_id = ?
                           ORDER BY CASE action WHEN 'SELL' THEN 0 ELSE 1 END, trade_amount""", (portfolio_id,))


def apply_rebalance(con, portfolio_id, note="Rebalance to target"):
    """Execute the recommended rebalance as ledger transactions (sells first). Caller commits."""
    trades = rebalance_trades(con, portfolio_id)
    for t in trades:
        add_trade(con, portfolio_id, t["ticker"], t["action"], abs(t["trade_units"]), t["price"], note=note)
    return trades


WHATIF_METRICS = [("Risk score", "risk_score"), ("Risk band", "risk_band"), ("Volatility (ann.)", "vol_model"),
                  ("VaR 95% (1d)", "var95"), ("CVaR 95% (1d)", "cvar95"), ("Max drawdown", "max_drawdown"),
                  ("Beta vs benchmark", "beta"), ("Effective # holdings", "effective_n")]


def what_if_rebalance(con, portfolio_id):
    """Apply the recommended rebalance to an in-memory COPY and compare before / after."""
    sim = connect(":memory:")
    con.backup(sim)
    before = records(sim, "SELECT * FROM v_portfolio_dashboard WHERE portfolio_id = ?", (portfolio_id,))[0]
    flags_b = sim.execute("SELECT COUNT(*) FROM v_diversification_flags WHERE portfolio_id = ?", (portfolio_id,)).fetchone()[0]
    breaches_b = sim.execute("SELECT COUNT(*) FROM v_limit_breaches WHERE portfolio_id = ? AND status = 'BREACH'", (portfolio_id,)).fetchone()[0]
    trades = apply_rebalance(sim, portfolio_id)
    after = records(sim, "SELECT * FROM v_portfolio_dashboard WHERE portfolio_id = ?", (portfolio_id,))[0]
    flags_a = sim.execute("SELECT COUNT(*) FROM v_diversification_flags WHERE portfolio_id = ?", (portfolio_id,)).fetchone()[0]
    breaches_a = sim.execute("SELECT COUNT(*) FROM v_limit_breaches WHERE portfolio_id = ? AND status = 'BREACH'", (portfolio_id,)).fetchone()[0]
    rows = [(label, before[k], after[k]) for label, k in WHATIF_METRICS]
    rows += [("Diversification flags", flags_b, flags_a), ("Limit breaches", breaches_b, breaches_a)]
    sim.close()
    return rows, trades


# --------------------------------------------------------------------------- Monte Carlo (numpy)
def _holdings_cov(con, portfolio_id):
    import numpy as np
    pos = records(con, "SELECT asset_id, ticker, asset_class, mkt_value FROM v_positions WHERE portfolio_id = ? ORDER BY asset_id", (portfolio_id,))
    ids = [p["asset_id"] for p in pos]
    cov = {(a, b): c for a, b, c in con.execute("SELECT a_id, b_id, cov_ann FROM v_cov_full")}
    S = np.array([[cov[(i, j)] for j in ids] for i in ids])
    return pos, np.array([p["mkt_value"] for p in pos]), S


def monte_carlo(con, portfolio_id, n_paths=20000, horizon_days=252, seed=7, annual_drift=None):
    """Volatility-driven simulation of the portfolio's P&L over the horizon.

    Multivariate-normal log-returns drawn from the engine's covariance matrix. Every non-cash asset is
    given the same expected arithmetic return (`annual_drift`, default = risk-free rate) so the output
    isolates the SHAPE of risk, not a return forecast. Because of volatility drag, the median outcome of a
    very volatile portfolio sits below its mean."""
    import numpy as np
    if annual_drift is None:
        annual_drift = con.execute("SELECT value FROM risk_config WHERE key = 'rf_rate'").fetchone()[0]
    pos, values, S = _holdings_cov(con, portfolio_id)
    T = horizon_days / 252.0
    mu = np.array([0.0 if p["asset_class"] == "Cash" else annual_drift for p in pos])
    rng = np.random.default_rng(seed)
    mean = (mu - 0.5 * np.diag(S)) * T
    X = rng.multivariate_normal(mean, S * T, size=n_paths, method="eigh")
    terminal = (values * np.exp(X)).sum(axis=1)
    v0 = values.sum()
    pnl = terminal / v0 - 1
    pct = {p: float(np.percentile(pnl, p)) for p in (1, 5, 25, 50, 75, 95, 99)}
    tail = pnl[pnl <= np.percentile(pnl, 5)]
    return {"start_value": float(v0), "horizon_days": horizon_days, "n_paths": n_paths,
            "annual_drift": float(annual_drift), "mean": float(pnl.mean()),
            "percentiles": pct, "expected_shortfall_5": float(tail.mean()),
            "prob_loss": float((pnl < 0).mean()), "prob_loss_10": float((pnl < -0.10).mean()),
            "prob_loss_20": float((pnl < -0.20).mean())}


# --------------------------------------------------------------------------- optimiser (scipy)
def optimize_min_variance(con, portfolio_id, band=0.10, asset_cap=0.30, universe="all"):
    """Minimum-variance long-only weights subject to:
         * each asset class within target +/- `band`
         * each non-cash asset <= `asset_cap`
         * weights sum to 1
       universe='held' restricts to current holdings; 'all' also allows unheld assets (excl. benchmark)."""
    import numpy as np
    from scipy.optimize import minimize

    held = {r["asset_id"]: r["weight"] for r in records(con, "SELECT asset_id, weight FROM v_positions WHERE portfolio_id = ?", (portfolio_id,))}
    assets = records(con, "SELECT asset_id, ticker, asset_class FROM assets WHERE is_benchmark = 0 ORDER BY asset_id")
    if universe == "held":
        assets = [a for a in assets if a["asset_id"] in held]
    ids = [a["asset_id"] for a in assets]
    cov = {(a, b): c for a, b, c in con.execute("SELECT a_id, b_id, cov_ann FROM v_cov_full")}
    S = np.array([[cov[(i, j)] for j in ids] for i in ids])
    w0 = np.array([held.get(i, 0.0) for i in ids])
    targets = {r["asset_class"]: r["target_weight"] for r in records(con, "SELECT asset_class, actual_weight, target_weight FROM v_class_allocation WHERE portfolio_id = ?", (portfolio_id,))}
    classes = sorted({a["asset_class"] for a in assets})

    cons = [{"type": "eq", "fun": lambda w: w.sum() - 1.0}]
    for c in classes:
        mask = np.array([1.0 if a["asset_class"] == c else 0.0 for a in assets])
        lo, hi = max(0.0, targets.get(c, 0.0) - band), min(1.0, targets.get(c, 0.0) + band)
        cons.append({"type": "ineq", "fun": lambda w, m=mask, lo=lo: m @ w - lo})
        cons.append({"type": "ineq", "fun": lambda w, m=mask, hi=hi: hi - m @ w})
    bounds = [(0.0, 1.0 if a["asset_class"] == "Cash" else asset_cap) for a in assets]

    res = minimize(lambda w: w @ S @ w, w0, jac=lambda w: 2 * S @ w, bounds=bounds,
                   constraints=cons, method="SLSQP", options={"maxiter": 500, "ftol": 1e-12})
    w = np.clip(res.x, 0, None)
    w = w / w.sum()
    out = [{"ticker": a["ticker"], "asset_class": a["asset_class"], "current": float(w0[i]), "suggested": float(w[i]),
            "change": float(w[i] - w0[i])} for i, a in enumerate(assets) if w0[i] > 1e-9 or w[i] > 5e-4]
    return {"success": bool(res.success), "message": str(res.message),
            "current_vol": float(np.sqrt(w0 @ S @ w0)), "suggested_vol": float(np.sqrt(w @ S @ w)),
            "weights": sorted(out, key=lambda r: -r["suggested"])}
