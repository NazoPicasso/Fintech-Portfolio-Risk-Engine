"""Plain-text report renderer: every section is a query against the SQL views."""
import engine

pct = lambda v: f"{v * 100:.1f}%"
pct2 = lambda v: f"{v * 100:.2f}%"
signed_pct = lambda v: f"{v * 100:+.1f}%"
usd = lambda v: f"{v:,.0f}"
susd = lambda v: f"{v:+,.0f}"
two = lambda v: f"{v:.2f}"
one = lambda v: f"{v:.1f}"


def table(con, title, sql, fmt=None, params=(), note=None):
    cols, rows = engine.fetch(con, sql, params)
    fmt = fmt or {}
    cells = [[(fmt[c](v) if c in fmt and v is not None else ("" if v is None else str(v)))
              for c, v in zip(cols, r)] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
    out = [f"\n=== {title} ==="]
    if note:
        out.append(note)
    if not cells:
        out.append("(none)")
        return "\n".join(out)
    out.append("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    out.append("  ".join("-" * w for w in widths))
    out += ["  ".join(v.ljust(w) for v, w in zip(r, widths)) for r in cells]
    return "\n".join(out)


def render(con, advanced=True):
    asof = engine.get_as_of(con)
    lookback = int(con.execute("SELECT value FROM risk_config WHERE key='lookback_days'").fetchone()[0])
    o = [f"PORTFOLIO RISK ENGINE | prices as of {asof} | {lookback}-day lookback"]
    T = lambda *a, **k: o.append(table(con, *a, **k))

    T("1. EXECUTIVE SUMMARY - what needs attention?", """
        SELECT name AS portfolio, total_value AS value, risk_score AS score, risk_band AS band,
               high_flags AS high_flags, total_flags AS flags, limit_breaches AS breaches,
               limit_warnings AS warns, needs_rebalance AS rebalance, worst_scenario,
               worst_scenario_pnl_pct AS worst_pnl
        FROM v_executive_summary ORDER BY risk_score DESC""",
      {"value": usd, "worst_pnl": signed_pct})

    T("2. RISK EXPOSURE SCORE (0-100) AND ITS COMPONENTS", """
        SELECT name AS portfolio, vol_score, conc_score, corr_score, tail_score, risk_score, risk_band AS band
        FROM v_risk_score ORDER BY risk_score DESC""",
      note="score = 40% volatility + 25% concentration + 15% correlation + 20% tail risk (weights in risk_config)")

    T("3. PERFORMANCE AND TAIL RISK (current holdings over the lookback window)", """
        SELECT name AS portfolio, ann_return AS return, vol_model AS vol, sharpe, sortino,
               max_drawdown AS max_dd, current_drawdown AS cur_dd, var95, cvar95, param_var95, beta
        FROM v_portfolio_dashboard ORDER BY risk_score DESC""",
      {"return": signed_pct, "vol": pct, "sharpe": two, "sortino": two, "max_dd": pct,
       "cur_dd": pct, "var95": pct2, "cvar95": pct2, "param_var95": pct2, "beta": two},
      note="var95/cvar95 = 1-day historical simulation; param_var95 = normal-distribution VaR for comparison")

    T("4. ALLOCATION VS TARGET", """
        SELECT p.name AS portfolio, ca.asset_class AS class, ca.actual_weight AS actual,
               ca.target_weight AS target, ca.drift
        FROM v_class_allocation ca JOIN portfolios p USING (portfolio_id)
        WHERE ca.actual_weight > 0 OR ca.target_weight > 0
        ORDER BY p.portfolio_id, ca.display_order""",
      {"actual": pct, "target": pct, "drift": lambda v: f"{round(v * 100, 1) + 0.0:+.1f} pts"})

    T("5. TOP RISK CONTRIBUTORS (share of variance vs share of capital)", """
        SELECT portfolio, ticker, weight, risk_share FROM (
          SELECT p.name AS portfolio, r.portfolio_id, r.ticker, r.weight, r.risk_share,
                 ROW_NUMBER() OVER (PARTITION BY r.portfolio_id ORDER BY r.risk_share DESC) AS rk
          FROM v_risk_contribution r JOIN portfolios p USING (portfolio_id))
        WHERE rk <= 2 ORDER BY portfolio_id, rk""", {"weight": pct, "risk_share": pct})

    T("6a. CROSS-ASSET CORRELATION BY CLASS PAIR (full window)", """
        SELECT ca.asset_class || ' / ' || cb.asset_class AS class_pair, ROUND(AVG(c.corr), 2) AS avg_corr
        FROM v_cov_full c
        JOIN assets ca ON ca.asset_id = c.a_id JOIN assets cb ON cb.asset_id = c.b_id
        WHERE c.a_id < c.b_id AND ca.asset_class <> 'Cash' AND cb.asset_class <> 'Cash'
          AND ca.is_benchmark = 0 AND cb.is_benchmark = 0
        GROUP BY class_pair ORDER BY avg_corr DESC""")

    T("6b. CORRELATION REGIME: 60-day vs full-window correlation to the benchmark", """
        SELECT ticker, asset_class AS class, corr_60d, corr_full, delta
        FROM v_corr_regime ORDER BY delta DESC LIMIT 6""",
      {"corr_60d": two, "corr_full": two, "delta": lambda v: f"{v:+.2f}"},
      note="Diversification that disappears when it is needed most shows up here.")

    T("7. DIVERSIFICATION GAPS", """
        SELECT p.name AS portfolio, f.severity, f.flag, f.detail
        FROM v_diversification_flags f JOIN portfolios p USING (portfolio_id)
        ORDER BY p.portfolio_id, CASE f.severity WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END""")

    T("8. RISK MANDATE: LIMITS AT WARN OR BREACH", """
        SELECT p.name AS portfolio, l.metric, l.actual, l.limit_value AS "limit", l.utilisation AS util, l.status
        FROM v_limit_breaches l JOIN portfolios p USING (portfolio_id)
        WHERE l.status <> 'OK' ORDER BY p.portfolio_id, l.utilisation DESC""",
      {"actual": lambda v: f"{v:.3f}", "limit": lambda v: f"{v:.3f}", "util": lambda v: f"{v * 100:.0f}%"})

    # stress matrix (pivot in Python for readability)
    scen = [r[0] for r in con.execute("SELECT name FROM scenarios ORDER BY scenario_id")]
    sel = ", ".join(f"MAX(CASE WHEN scenario = '{s}' THEN pnl_pct END) AS \"{s}\"" for s in scen)
    T("9. STRESS TESTS: portfolio P&L under each scenario", f"""
        SELECT p.name AS portfolio, {sel}
        FROM v_stress_summary s JOIN portfolios p USING (portfolio_id)
        GROUP BY p.portfolio_id, p.name ORDER BY p.portfolio_id""",
      {s: signed_pct for s in scen}, note="Shocks are instantaneous price moves; edit scenarios / scenario_shocks to add your own.")

    T("10. PERFORMANCE ATTRIBUTION: best and worst contributor (last quarter)", """
        SELECT portfolio, ticker, asset_return AS asset_ret, pnl, contribution AS contrib FROM (
          SELECT p.name AS portfolio, a.portfolio_id, a.ticker, a.asset_return, a.pnl, a.contribution,
                 ROW_NUMBER() OVER (PARTITION BY a.portfolio_id ORDER BY a.pnl DESC) AS best,
                 ROW_NUMBER() OVER (PARTITION BY a.portfolio_id ORDER BY a.pnl ASC)  AS worst
          FROM v_attribution a JOIN portfolios p USING (portfolio_id))
        WHERE best = 1 OR worst = 1 ORDER BY portfolio_id, pnl DESC""",
      {"asset_ret": signed_pct, "pnl": susd, "contrib": lambda v: f"{v * 100:+.2f}%"})

    T("11. DIVERSIFIER IDEAS (lowest correlation to the portfolio, not yet held)", """
        SELECT p.name AS portfolio, d.ticker, d.asset_class AS class, d.corr_to_portfolio AS corr, d.asset_vol AS vol
        FROM v_diversifiers d JOIN portfolios p USING (portfolio_id)
        WHERE d.rk <= 2 AND p.portfolio_id IN (SELECT portfolio_id FROM v_rebalance_class WHERE action <> 'HOLD')
        ORDER BY p.portfolio_id, d.rk""", {"corr": two, "vol": pct})

    T("12a. REBALANCING PLAN: class level (+ buy / - sell)", """
        SELECT p.name AS portfolio, rc.asset_class AS class, rc.actual_weight AS actual,
               rc.target_weight AS target, rc.action, rc.trade_amount AS usd
        FROM v_rebalance_class rc JOIN portfolios p USING (portfolio_id)
        WHERE rc.action <> 'HOLD' ORDER BY p.portfolio_id, rc.display_order""",
      {"actual": pct, "target": pct, "usd": susd},
      note="Trigger: any class more than the drift band from target rebalances the whole portfolio.")

    T("12b. REBALANCING PLAN: asset level", """
        SELECT p.name AS portfolio, ra.ticker, ra.action, ra.trade_amount AS usd, ra.trade_units AS units, ra.note
        FROM v_rebalance_assets ra JOIN portfolios p USING (portfolio_id)
        ORDER BY p.portfolio_id, ra.trade_amount""", {"usd": susd, "units": lambda v: f"{v:+,.3f}"})

    T("13. RISK-PARITY BENCHMARK (inverse-volatility weights, same cash)", """
        SELECT p.name AS portfolio, c.current_vol, c.riskparity_vol AS riskparity_vol,
               c.current_vol - c.riskparity_vol AS vol_reduction
        FROM v_riskparity_compare c JOIN portfolios p USING (portfolio_id) ORDER BY p.portfolio_id""",
      {"current_vol": pct, "riskparity_vol": pct, "vol_reduction": pct})

    n_snap = con.execute("SELECT COUNT(*) FROM risk_snapshots").fetchone()[0]
    if n_snap:
        T("14a. RISK-SCORE TREND (latest snapshot vs previous)", """
            SELECT p.name AS portfolio, t.as_of_date AS as_of, t.risk_score AS score, t.risk_band AS band, t.change
            FROM v_risk_trend t JOIN portfolios p USING (portfolio_id)
            WHERE t.as_of_date = (SELECT MAX(as_of_date) FROM risk_snapshots) ORDER BY t.risk_score DESC""",
          {"change": lambda v: f"{v:+.1f}"})
        T("14b. ALERTS", """
            SELECT a.as_of_date AS date, p.name AS portfolio, a.alert_type AS type, a.severity, a.message
            FROM risk_alerts a JOIN portfolios p USING (portfolio_id) ORDER BY a.as_of_date, a.alert_id""")

    T("15. DATA QUALITY", "SELECT * FROM v_data_quality", note="No rows = all checks passed.")

    if advanced:
        o.append(_advanced(con))
    return "\n".join(o) + "\n"


def _advanced(con):
    out = ["\n" + "=" * 78, "ADVANCED ANALYTICS (Python: what-if simulation, Monte Carlo, optimiser)", "=" * 78]
    pids = [r[0] for r in con.execute("SELECT portfolio_id FROM v_rebalance_class GROUP BY portfolio_id HAVING SUM(action <> 'HOLD') > 0")]
    for pid in pids:
        name = con.execute("SELECT name FROM portfolios WHERE portfolio_id = ?", (pid,)).fetchone()[0]
        rows, _ = engine.what_if_rebalance(con, pid)
        out.append(f"\n--- What-if: rebalance '{name}' to target (simulated on a copy of the database) ---")
        out.append(f"{'metric':<24}{'before':>12}{'after':>12}")
        for label, b, a in rows:
            f = (lambda v: f"{v:.3f}" if isinstance(v, float) else str(v))
            out.append(f"{label:<24}{f(b):>12}{f(a):>12}")

    out.append("\n--- Monte Carlo: 1-year P&L distribution (20,000 paths) ---")
    out.append(f"{'portfolio':<22}{'p5':>9}{'median':>9}{'p95':>9}{'ES(5%)':>9}{'P(loss>10%)':>13}{'P(loss>20%)':>13}")
    for pid, name in con.execute("SELECT portfolio_id, name FROM portfolios ORDER BY portfolio_id").fetchall():
        m = engine.monte_carlo(con, pid)
        p = m["percentiles"]
        out.append(f"{name:<22}{p[5]*100:>8.1f}%{p[50]*100:>8.1f}%{p[95]*100:>8.1f}%{m['expected_shortfall_5']*100:>8.1f}%"
                   f"{m['prob_loss_10']*100:>12.0f}%{m['prob_loss_20']*100:>12.0f}%")
    out.append("(equal expected return for all non-cash assets = risk-free rate; shows risk shape, not a forecast)")

    out.append("\n--- Minimum-variance optimiser (classes within target +/-10 pts, assets <= 30%) ---")
    out.append(f"{'portfolio':<22}{'current vol':>12}{'min-var vol':>13}   top suggested weights")
    for pid, name in con.execute("SELECT portfolio_id, name FROM portfolios ORDER BY portfolio_id").fetchall():
        o = engine.optimize_min_variance(con, pid)
        top = ", ".join(f"{w['ticker']} {w['suggested']*100:.0f}%" for w in o["weights"][:4])
        out.append(f"{name:<22}{o['current_vol']*100:>11.1f}%{o['suggested_vol']*100:>12.1f}%   {top}")
    return "\n".join(out)
