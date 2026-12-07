"""
Exports a shareable package from the database:
    <out>/risk_report.html   self-contained report (charts embedded)
    <out>/charts/*.png       individual charts   (needs matplotlib)
    <out>/csv/*.csv          every key view as CSV

    python export_report.py [--db portfolio_risk.db] [--out export]
"""
import argparse
import base64
import csv
import html
import os

import engine

BAND_COLORS = {"LOW": "#2e9e6b", "MODERATE": "#e0a82e", "HIGH": "#e6762e", "EXTREME": "#cf3b3b"}
COMP_COLORS = {"Volatility": "#3b6fb6", "Concentration": "#8a6bbd", "Correlation": "#3fa7a0", "Tail risk": "#d1623f"}
CLASS_COLORS = {"Cash": "#9aa5b1", "Bond": "#4c8bd4", "Stock": "#3aa17e", "Commodity": "#d4a62e", "Crypto": "#c8553d"}


# ------------------------------------------------------------------ CSV
CSV_VIEWS = {
    "dashboard": "SELECT * FROM v_portfolio_dashboard ORDER BY portfolio_id",
    "risk_scores": "SELECT * FROM v_risk_score ORDER BY portfolio_id",
    "positions": "SELECT p.name AS portfolio, v.* FROM v_positions v JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id, mkt_value DESC",
    "flags": "SELECT p.name AS portfolio, f.severity, f.flag, f.detail FROM v_diversification_flags f JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id",
    "limits": "SELECT p.name AS portfolio, l.* FROM v_limit_breaches l JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id",
    "stress": "SELECT p.name AS portfolio, s.scenario, s.pnl, s.pnl_pct FROM v_stress_summary s JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id, scenario_id",
    "rebalance_assets": "SELECT p.name AS portfolio, r.ticker, r.action, r.trade_amount, r.trade_units, r.price, r.note FROM v_rebalance_assets r JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id",
    "risk_contribution": "SELECT p.name AS portfolio, r.ticker, r.weight, r.risk_share FROM v_risk_contribution r JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id, risk_share DESC",
    "attribution": "SELECT p.name AS portfolio, a.* FROM v_attribution a JOIN portfolios p USING (portfolio_id) ORDER BY portfolio_id, pnl DESC",
    "correlation_matrix_pairs": "SELECT a.ticker AS asset_a, b.ticker AS asset_b, c.corr FROM v_cov_full c JOIN assets a ON a.asset_id = c.a_id JOIN assets b ON b.asset_id = c.b_id ORDER BY 1, 2",
    "risk_snapshots": "SELECT p.name AS portfolio, s.* FROM risk_snapshots s JOIN portfolios p USING (portfolio_id) ORDER BY as_of_date, portfolio_id",
    "alerts": "SELECT p.name AS portfolio, a.* FROM risk_alerts a JOIN portfolios p USING (portfolio_id) ORDER BY as_of_date, alert_id",
    "data_quality": "SELECT * FROM v_data_quality",
}


def write_csvs(con, out):
    d = os.path.join(out, "csv")
    os.makedirs(d, exist_ok=True)
    paths = []
    for name, sql in CSV_VIEWS.items():
        cols, rows = engine.fetch(con, sql)
        p = os.path.join(d, f"{name}.csv")
        with open(p, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            w.writerows(rows)
        paths.append(p)
    return paths


# ------------------------------------------------------------------ charts
def make_charts(con, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
    except ImportError:
        return {}
    d = os.path.join(out, "charts")
    os.makedirs(d, exist_ok=True)
    plt.rcParams.update({"font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
                         "axes.grid": True, "grid.alpha": 0.25, "figure.dpi": 130})
    charts = {}

    def save(fig, name, title):
        p = os.path.join(d, name)
        fig.savefig(p, bbox_inches="tight", facecolor="white")
        plt.close(fig)
        charts[name] = (p, title)

    names = {r[0]: r[1] for r in con.execute("SELECT portfolio_id, name FROM portfolios")}

    # 1. score breakdown ------------------------------------------------------------
    sc = engine.records(con, "SELECT * FROM v_risk_score ORDER BY risk_score")
    w = dict(con.execute("SELECT key, value FROM risk_config WHERE key IN ('w_vol','w_conc','w_corr','w_tail')").fetchall())
    fig, ax = plt.subplots(figsize=(8, 3.6))
    left = np.zeros(len(sc))
    for label, col, wk in (("Volatility", "vol_score", "w_vol"), ("Concentration", "conc_score", "w_conc"),
                           ("Correlation", "corr_score", "w_corr"), ("Tail risk", "tail_score", "w_tail")):
        vals = np.array([r[col] * w[wk] for r in sc])
        ax.barh([r["name"] for r in sc], vals, left=left, color=COMP_COLORS[label], label=label)
        left += vals
    for i, r in enumerate(sc):
        ax.text(left[i] + 1, i, f"{r['risk_score']:.1f}  {r['risk_band']}", va="center", fontweight="bold",
                color=BAND_COLORS[r["risk_band"]])
    ax.set_xlim(0, max(left) + 22)
    ax.set_xlabel("Risk Exposure Score (weighted contribution of each component)")
    ax.legend(ncol=4, loc="upper center", bbox_to_anchor=(0.5, 1.14), frameon=False)
    ax.grid(axis="y", visible=False)
    save(fig, "score_breakdown.png", "Risk Exposure Score and what drives it")

    # 2. correlation heatmap ---------------------------------------------------------
    assets = engine.records(con, """SELECT a.asset_id, a.ticker FROM assets a JOIN asset_classes c USING (asset_class)
                                    WHERE a.asset_class <> 'Cash' ORDER BY a.is_benchmark, c.display_order, a.ticker""")
    ids = [a["asset_id"] for a in assets]
    cm = {(a, b): c for a, b, c in con.execute("SELECT a_id, b_id, corr FROM v_cov_full")}
    M = np.array([[cm[(i, j)] for j in ids] for i in ids])
    fig, ax = plt.subplots(figsize=(6.4, 5.4))
    im = ax.imshow(M, cmap="RdBu_r", vmin=-1, vmax=1)
    ax.set_xticks(range(len(ids))); ax.set_yticks(range(len(ids)))
    ax.set_xticklabels([a["ticker"] for a in assets], rotation=45, ha="right")
    ax.set_yticklabels([a["ticker"] for a in assets])
    for i in range(len(ids)):
        for j in range(len(ids)):
            ax.text(j, i, f"{M[i, j]:.2f}", ha="center", va="center", fontsize=6.5,
                    color="white" if abs(M[i, j]) > 0.6 else "#222")
    ax.grid(False)
    fig.colorbar(im, shrink=0.8, label="correlation")
    save(fig, "correlation_heatmap.png", "Cross-asset correlation (daily returns, lookback window)")

    # 3. weight vs risk share --------------------------------------------------------
    fig, axes = plt.subplots(2, 3, figsize=(11, 6.4), sharey=True, constrained_layout=True)
    for ax, pid in zip(axes.flat, sorted(names)):
        rc = engine.records(con, "SELECT ticker, weight, risk_share FROM v_risk_contribution WHERE portfolio_id=? AND ticker <> 'USD' ORDER BY risk_share DESC", (pid,))
        x = np.arange(len(rc))
        ax.bar(x - 0.2, [r["weight"] * 100 for r in rc], 0.4, label="% of capital", color="#9aa5b1")
        ax.bar(x + 0.2, [r["risk_share"] * 100 for r in rc], 0.4, label="% of risk", color="#cf3b3b")
        ax.set_xticks(x); ax.set_xticklabels([r["ticker"] for r in rc], rotation=60, fontsize=7)
        ax.set_title(names[pid], fontsize=9)
    axes.flat[0].legend(frameon=False, fontsize=8)
    for ax in list(axes.flat)[len(names):]:
        ax.axis("off")
    fig.supylabel("%")
    save(fig, "risk_vs_capital.png", "Where the risk really sits: share of capital vs share of portfolio variance")

    # 4. drawdowns ----------------------------------------------------------------------
    fig, ax = plt.subplots(figsize=(8, 3.8))
    for pid in sorted(names):
        rows = con.execute("SELECT price_date, drawdown FROM v_portfolio_drawdown WHERE portfolio_id=? ORDER BY price_date", (pid,)).fetchall()
        ax.plot(range(len(rows)), [r[1] * 100 for r in rows], label=names[pid], lw=1.4)
    ax.set_xlabel("trading days in window"); ax.set_ylabel("drawdown %")
    ax.legend(frameon=False, fontsize=8, ncol=2)
    save(fig, "drawdowns.png", "Drawdown from peak (current holdings applied to the lookback window)")

    # 5. stress heatmap ----------------------------------------------------------------------
    scen = [r[0] for r in con.execute("SELECT name FROM scenarios ORDER BY scenario_id")]
    S = np.array([[con.execute("SELECT pnl_pct FROM v_stress_summary WHERE portfolio_id=? AND scenario=?", (pid, s)).fetchone()[0] * 100
                   for s in scen] for pid in sorted(names)])
    fig, ax = plt.subplots(figsize=(8.2, 3.6))
    lim = max(abs(S).max(), 1)
    im = ax.imshow(S, cmap="RdYlGn", vmin=-lim, vmax=lim, aspect="auto")
    ax.set_xticks(range(len(scen))); ax.set_xticklabels(scen, rotation=20, ha="right")
    ax.set_yticks(range(len(names))); ax.set_yticklabels([names[p] for p in sorted(names)])
    for i in range(S.shape[0]):
        for j in range(S.shape[1]):
            ax.text(j, i, f"{S[i, j]:+.1f}%", ha="center", va="center", fontsize=8)
    ax.grid(False)
    save(fig, "stress_heatmap.png", "Stress tests: portfolio P&L by scenario")

    # 6. rolling correlation to benchmark --------------------------------------------------------
    fig, ax = plt.subplots(figsize=(8, 3.8))
    for tk, col in (("BTC", "#c8553d"), ("ETH", "#e08a6b"), ("NVDA", "#3b6fb6"), ("JNJ", "#3aa17e"), ("AGG", "#8a6bbd"), ("GLD", "#d4a62e")):
        rows = con.execute("""SELECT r.price_date, r.roll_corr FROM v_rolling_corr r JOIN assets a USING (asset_id)
                              WHERE a.ticker=? ORDER BY r.price_date""", (tk,)).fetchall()
        if rows:
            ax.plot(range(len(rows)), [r[1] for r in rows], label=tk, color=col, lw=1.4)
    ax.axhline(0, color="#555", lw=0.8)
    ax.set_xlabel("days since first full 60-day window"); ax.set_ylabel("correlation to SPY")
    ax.legend(frameon=False, ncol=6, fontsize=8, loc="upper center", bbox_to_anchor=(0.5, 1.13))
    save(fig, "rolling_correlation.png", "Rolling 60-day correlation to the benchmark (watch crypto in the stress episode)")

    # 7. allocation vs target ---------------------------------------------------------------------
    classes = [r[0] for r in con.execute("SELECT asset_class FROM asset_classes ORDER BY display_order")]
    fig, ax = plt.subplots(figsize=(8.6, 4))
    xs, labels = [], []
    for k, pid in enumerate(sorted(names)):
        for j, (col, lab) in enumerate((("actual_weight", "actual"), ("target_weight", "target"))):
            x = k * 3 + j
            bottom = 0.0
            for c in classes:
                v = con.execute(f"SELECT {col} FROM v_class_allocation WHERE portfolio_id=? AND asset_class=?", (pid, c)).fetchone()[0] * 100
                ax.bar(x, v, bottom=bottom, color=CLASS_COLORS[c], label=c if (k == 0 and j == 0) else None, width=0.85)
                bottom += v
            xs.append(x); labels.append(lab)
    ax.set_xticks(xs); ax.set_xticklabels(labels, fontsize=7)
    for k, pid in enumerate(sorted(names)):
        ax.text(k * 3 + 0.5, -14, names[pid], ha="center", fontsize=8)
    ax.set_ylabel("% of portfolio"); ax.legend(ncol=5, frameon=False, loc="upper center", bbox_to_anchor=(0.5, 1.12))
    ax.grid(axis="x", visible=False)
    save(fig, "allocation_vs_target.png", "Allocation vs target by asset class")

    # 8. risk history -------------------------------------------------------------------------------
    if con.execute("SELECT COUNT(*) FROM risk_snapshots").fetchone()[0]:
        fig, ax = plt.subplots(figsize=(8, 3.6))
        for pid in sorted(names):
            rows = con.execute("SELECT as_of_date, risk_score FROM risk_snapshots WHERE portfolio_id=? ORDER BY as_of_date", (pid,)).fetchall()
            ax.plot([r[0] for r in rows], [r[1] for r in rows], marker="o", ms=3, label=names[pid])
        for key, ls in (("band_low_max", ":"), ("band_mod_max", ":"), ("band_high_max", ":")):
            ax.axhline(con.execute("SELECT value FROM risk_config WHERE key=?", (key,)).fetchone()[0], color="#888", ls=ls, lw=0.8)
        ax.set_ylabel("risk score"); ax.tick_params(axis="x", rotation=45, labelsize=7)
        ax.legend(frameon=False, fontsize=8, ncol=2)
        save(fig, "risk_history.png", "Risk-score history (snapshots, constant current holdings)")

    # 9. rebalance effect ----------------------------------------------------------------------------
    pids = [r[0] for r in con.execute("SELECT portfolio_id FROM v_rebalance_class GROUP BY portfolio_id HAVING SUM(action <> 'HOLD') > 0 ORDER BY portfolio_id")]
    if pids:
        before, after = [], []
        for pid in pids:
            rows, _ = engine.what_if_rebalance(con, pid)
            before.append(rows[0][1]); after.append(rows[0][2])
        fig, ax = plt.subplots(figsize=(7, 3.4))
        x = np.arange(len(pids))
        ax.bar(x - 0.2, before, 0.4, color="#cf3b3b", label="before")
        ax.bar(x + 0.2, after, 0.4, color="#2e9e6b", label="after rebalance")
        for i in range(len(pids)):
            ax.text(x[i] - 0.2, before[i] + 1, f"{before[i]:.0f}", ha="center", fontsize=8)
            ax.text(x[i] + 0.2, after[i] + 1, f"{after[i]:.0f}", ha="center", fontsize=8)
        ax.set_xticks(x); ax.set_xticklabels([names[p] for p in pids], fontsize=8); ax.set_ylabel("risk score")
        ax.legend(frameon=False); ax.grid(axis="x", visible=False)
        save(fig, "rebalance_effect.png", "What-if: Risk Exposure Score before and after rebalancing to target")
    return charts


# ------------------------------------------------------------------ HTML
def _b64(path):
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def _fmt(v, kind=None):
    if v is None:
        return ""
    if kind == "pct":
        return f"{v * 100:.1f}%"
    if kind == "pct2":
        return f"{v * 100:.2f}%"
    if kind == "spct":
        return f"{v * 100:+.1f}%"
    if kind == "usd":
        return f"{v:,.0f}"
    if kind == "susd":
        return f"{v:+,.0f}"
    if kind == "two":
        return f"{v:.2f}"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def html_table(con, sql, kinds=None, params=()):
    cols, rows = engine.fetch(con, sql, params)
    kinds = kinds or {}
    if not rows:
        return "<p class='muted'>None.</p>"
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = []
    for r in rows:
        tds = []
        for c, v in zip(cols, r):
            txt = html.escape(_fmt(v, kinds.get(c)))
            cls = ""
            if c in ("risk_band", "band") or (c == "status" and v in ("BREACH", "WARN", "OK")) or c == "severity":
                key = {"BREACH": "EXTREME", "WARN": "HIGH", "OK": "LOW", "MEDIUM": "MODERATE", "INFO": "LOW"}.get(v, v)
                txt = f"<span class='pill' style='background:{BAND_COLORS.get(key, '#888')}'>{txt}</span>"
            elif isinstance(v, (int, float)):
                cls = " class='num'"
            tds.append(f"<td{cls}>{txt}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    return f"<div class='scroll'><table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"


CSS = """
:root{--bg:#fff;--fg:#1c2330;--muted:#667085;--card:#f6f8fb;--line:#dfe4ec;--accent:#3b6fb6}
@media (prefers-color-scheme:dark){:root{--bg:#10151d;--fg:#e6eaf2;--muted:#9aa5b8;--card:#171e2a;--line:#2a3445;--accent:#7fa6e6}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif}
main{max-width:1080px;margin:0 auto;padding:28px 20px 60px}h1{margin:0 0 4px;font-size:26px}h2{margin:38px 0 8px;font-size:19px;border-bottom:1px solid var(--line);padding-bottom:6px}
.muted{color:var(--muted);font-size:13px}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{padding:6px 9px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{background:var(--card);font-weight:600}td.num{text-align:right;font-variant-numeric:tabular-nums}
.pill{color:#fff;border-radius:10px;padding:1px 9px;font-size:12px;font-weight:600}
figure{margin:12px 0;background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px;text-align:center}figure img{max-width:100%;height:auto}figcaption{font-size:12px;color:#556;margin-top:4px}
.note{background:var(--card);border-left:3px solid var(--accent);padding:8px 12px;border-radius:4px;font-size:13px;margin:10px 0}
"""


def build_html(con, charts):
    asof = engine.get_as_of(con)
    lookback = int(con.execute("SELECT value FROM risk_config WHERE key='lookback_days'").fetchone()[0])
    parts = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
             f"<title>Portfolio Risk Report</title><style>{CSS}</style></head><body><main>",
             f"<h1>Portfolio Risk Report</h1><div class='muted'>Prices as of {asof} &middot; {lookback}-day lookback &middot; synthetic sample data</div>"]

    def fig(name):
        if name in charts:
            p, title = charts[name]
            parts.append(f"<figure><img alt='{html.escape(title)}' src='data:image/png;base64,{_b64(p)}'><figcaption>{html.escape(title)}</figcaption></figure>")

    def section(title, sql=None, kinds=None, chart=None, note=None, params=()):
        parts.append(f"<h2>{html.escape(title)}</h2>")
        if note:
            parts.append(f"<div class='note'>{note}</div>")
        if chart:
            for c in ([chart] if isinstance(chart, str) else chart):
                fig(c)
        if sql:
            parts.append(html_table(con, sql, kinds, params))

    section("1. Executive summary", """
        SELECT name AS portfolio, total_value AS value, risk_score AS score, risk_band AS band, high_flags, total_flags AS flags,
               limit_breaches AS breaches, limit_warnings AS warns, needs_rebalance AS rebalance,
               worst_scenario, worst_scenario_pnl_pct AS worst_pnl
        FROM v_executive_summary ORDER BY risk_score DESC""", {"value": "usd", "worst_pnl": "spct"}, chart="score_breakdown.png",
            note="Score = 40% volatility + 25% concentration + 15% correlation + 20% tail risk (1-day 95% CVaR). Bands: LOW &lt;20, MODERATE &lt;40, HIGH &lt;60, EXTREME.")
    section("2. Performance and tail risk", """
        SELECT name AS portfolio, ann_return AS return, vol_model AS vol, sharpe, sortino, max_drawdown AS max_dd,
               current_drawdown AS cur_dd, var95, cvar95, param_var95, beta
        FROM v_portfolio_dashboard ORDER BY risk_score DESC""",
            {"return": "spct", "vol": "pct", "sharpe": "two", "sortino": "two", "max_dd": "pct", "cur_dd": "pct",
             "var95": "pct2", "cvar95": "pct2", "param_var95": "pct2", "beta": "two"}, chart="drawdowns.png",
            note="Current holdings applied to the lookback window. VaR / CVaR are 1-day historical simulation; param_var95 is the normal-distribution estimate for comparison.")
    section("3. Allocation vs target", """
        SELECT p.name AS portfolio, ca.asset_class AS class, ca.actual_weight AS actual, ca.target_weight AS target, ca.drift
        FROM v_class_allocation ca JOIN portfolios p USING (portfolio_id)
        WHERE ca.actual_weight > 0 OR ca.target_weight > 0 ORDER BY p.portfolio_id, ca.display_order""",
            {"actual": "pct", "target": "pct", "drift": "spct"}, chart="allocation_vs_target.png")
    section("4. Where the risk really sits", """
        SELECT portfolio, ticker, weight, risk_share FROM (
          SELECT p.name AS portfolio, r.portfolio_id, r.ticker, r.weight, r.risk_share,
                 ROW_NUMBER() OVER (PARTITION BY r.portfolio_id ORDER BY r.risk_share DESC) AS rk
          FROM v_risk_contribution r JOIN portfolios p USING (portfolio_id)) WHERE rk <= 2 ORDER BY portfolio_id, rk""",
            {"weight": "pct", "risk_share": "pct"}, chart="risk_vs_capital.png")
    section("5. Correlation", """
        SELECT ticker, asset_class AS class, corr_60d, corr_full, delta FROM v_corr_regime ORDER BY delta DESC LIMIT 8""",
            {"corr_60d": "two", "corr_full": "two", "delta": "two"}, chart=["correlation_heatmap.png", "rolling_correlation.png"],
            note="Table: correlation to the benchmark over the last 60 days vs the full window. A large positive delta means diversification is eroding.")
    section("6. Diversification gaps", """
        SELECT p.name AS portfolio, f.severity, f.flag, f.detail FROM v_diversification_flags f JOIN portfolios p USING (portfolio_id)
        ORDER BY p.portfolio_id, CASE f.severity WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END""")
    section("7. Risk mandate: limits at warn or breach", """
        SELECT p.name AS portfolio, l.metric, l.actual, l.limit_value AS "limit", l.utilisation AS util, l.status
        FROM v_limit_breaches l JOIN portfolios p USING (portfolio_id) WHERE l.status <> 'OK'
        ORDER BY p.portfolio_id, l.utilisation DESC""", {"util": "pct"})
    section("8. Stress tests", """
        SELECT p.name AS portfolio, s.scenario, s.pnl, s.pnl_pct FROM v_stress_summary s JOIN portfolios p USING (portfolio_id)
        WHERE s.pnl_pct = (SELECT MIN(pnl_pct) FROM v_stress_summary x WHERE x.portfolio_id = s.portfolio_id)
        ORDER BY p.portfolio_id""", {"pnl": "susd", "pnl_pct": "spct"}, chart="stress_heatmap.png",
            note="Table shows each portfolio's worst scenario. Shocks are instantaneous price moves defined in <code>scenario_shocks</code>.")
    section("9. Rebalancing", """
        SELECT p.name AS portfolio, ra.ticker, ra.action, ra.trade_amount AS usd, ra.trade_units AS units, ra.note
        FROM v_rebalance_assets ra JOIN portfolios p USING (portfolio_id) ORDER BY p.portfolio_id, ra.trade_amount""",
            {"usd": "susd"}, chart="rebalance_effect.png",
            note="Trigger-based: if any asset class is outside the drift band the whole portfolio returns to target. The chart simulates the trades on a copy of the database.")
    if "risk_history.png" in charts:
        section("10. Risk history and alerts", """
            SELECT a.as_of_date AS date, p.name AS portfolio, a.alert_type AS type, a.severity, a.message
            FROM risk_alerts a JOIN portfolios p USING (portfolio_id) ORDER BY a.as_of_date, a.alert_id""", chart="risk_history.png")
    section("11. Data quality", "SELECT * FROM v_data_quality", note="An empty table means every check passed.")
    parts.append("<h2>Method and caveats</h2><div class='note'>Statistics use the trailing lookback window of daily returns. Portfolio volatility uses the full covariance "
                 "matrix. History applies <em>current</em> holdings to past prices (a what-if, not a track record). Sample prices are simulated. "
                 "Educational project, not investment advice.</div></main></body></html>")
    return "".join(parts)


def export(con, out="export"):
    os.makedirs(out, exist_ok=True)
    charts = make_charts(con, out)
    csvs = write_csvs(con, out)
    path = os.path.join(out, "risk_report.html")
    with open(path, "w") as f:
        f.write(build_html(con, charts))
    print(f"Wrote {path} ({os.path.getsize(path) / 1024:.0f} KB), {len(charts)} charts, {len(csvs)} CSVs in {out}/")
    return path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=engine.DEFAULT_DB)
    ap.add_argument("--out", default="export")
    a = ap.parse_args()
    c = engine.connect(a.db)
    export(c, a.out)
