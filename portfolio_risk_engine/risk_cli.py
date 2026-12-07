"""
Command-line interface for the Portfolio Risk Engine (works on a persisted SQLite file).

    python risk_cli.py init                          build portfolio_risk.db from the SQL files + sample data
    python risk_cli.py report [--fast]               full text report
    python risk_cli.py score                         risk scores only (quick)
    python risk_cli.py check                         data-quality checks
    python risk_cli.py trade -p 3 -t BTC --side SELL --qty 0.02      record a trade (triggers update holdings)
    python risk_cli.py whatif -p 5                   simulate the recommended rebalance on a copy
    python risk_cli.py rebalance -p 5 [--apply]      show (or execute) the recommended trades
    python risk_cli.py snapshot [--as-of 2026-09-30] store risk metrics (alerts fire automatically)
    python risk_cli.py backfill [--steps 13 --every 10]   build historical snapshots
    python risk_cli.py alerts                        list alerts
    python risk_cli.py montecarlo -p 4               1-year P&L distribution
    python risk_cli.py optimize -p 4                 minimum-variance weights
    python risk_cli.py export --out export           HTML report, charts and CSVs
"""
import argparse
import os
import sqlite3
import sys

import engine
import report


def need_db(path):
    if not os.path.exists(path):
        sys.exit(f"{path} not found. Run:  python risk_cli.py init")
    return engine.connect(path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=engine.DEFAULT_DB, help="SQLite file (default: portfolio_risk.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    r = sub.add_parser("report"); r.add_argument("--fast", action="store_true")
    sub.add_parser("score"); sub.add_parser("check"); sub.add_parser("alerts")
    t = sub.add_parser("trade")
    t.add_argument("-p", "--portfolio", type=int, required=True); t.add_argument("-t", "--ticker", required=True)
    t.add_argument("--side", choices=["BUY", "SELL", "buy", "sell"], required=True)
    t.add_argument("--qty", type=float, required=True); t.add_argument("--price", type=float); t.add_argument("--date")
    for name in ("whatif", "montecarlo", "optimize"):
        s = sub.add_parser(name); s.add_argument("-p", "--portfolio", type=int, required=True)
    rb = sub.add_parser("rebalance"); rb.add_argument("-p", "--portfolio", type=int, required=True); rb.add_argument("--apply", action="store_true")
    sn = sub.add_parser("snapshot"); sn.add_argument("--as-of")
    bf = sub.add_parser("backfill"); bf.add_argument("--steps", type=int, default=13); bf.add_argument("--every", type=int, default=10)
    ex = sub.add_parser("export"); ex.add_argument("--out", default="export")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        if os.path.exists(a.db):
            os.remove(a.db)
        con = engine.connect(a.db); engine.build(con); con.commit()
        print(f"Built {a.db}: {con.execute('SELECT COUNT(*) FROM portfolios').fetchone()[0]} portfolios, "
              f"{con.execute('SELECT COUNT(*) FROM prices').fetchone()[0]} prices, as of {engine.get_as_of(con)}")
        return
    con = need_db(a.db)

    if a.cmd == "report":
        print(report.render(con, advanced=not a.fast))
    elif a.cmd == "score":
        print(report.table(con, "RISK EXPOSURE SCORES", """
            SELECT name AS portfolio, vol_score, conc_score, corr_score, tail_score, risk_score, risk_band AS band
            FROM v_risk_score ORDER BY risk_score DESC"""))
    elif a.cmd == "check":
        print(report.table(con, "DATA QUALITY", "SELECT * FROM v_data_quality", note="No rows = all checks passed."))
    elif a.cmd == "alerts":
        print(report.table(con, "ALERTS", """
            SELECT a.as_of_date AS date, p.name AS portfolio, a.alert_type AS type, a.severity, a.message
            FROM risk_alerts a JOIN portfolios p USING (portfolio_id) ORDER BY a.as_of_date, a.alert_id"""))
    elif a.cmd == "trade":
        try:
            engine.add_trade(con, a.portfolio, a.ticker, a.side, a.qty, a.price, a.date, note="CLI trade")
        except (sqlite3.IntegrityError, ValueError) as e:
            sys.exit(f"Trade rejected: {e}")
        con.commit()
        print(report.table(con, f"POSITIONS: portfolio {a.portfolio}", """
            SELECT ticker, quantity, avg_cost, price, mkt_value, weight FROM v_positions
            WHERE portfolio_id = ? ORDER BY mkt_value DESC""", {"weight": report.pct, "mkt_value": report.usd}, params=(a.portfolio,)))
    elif a.cmd == "whatif":
        rows, trades = engine.what_if_rebalance(con, a.portfolio)
        print(f"{'metric':<24}{'before':>12}{'after':>12}")
        for label, b, af in rows:
            f = (lambda v: f"{v:.3f}" if isinstance(v, float) else str(v))
            print(f"{label:<24}{f(b):>12}{f(af):>12}")
    elif a.cmd == "rebalance":
        trades = engine.apply_rebalance(con, a.portfolio) if a.apply else engine.rebalance_trades(con, a.portfolio)
        if not trades:
            print("Portfolio is within the drift band: no trades.")
        for t_ in trades:
            print(f"{t_['action']:<5}{t_['ticker']:<6}{t_['trade_amount']:>12,.0f}  {t_['trade_units']:>14,.4f} units  ({t_['note']})")
        if a.apply:
            con.commit(); print("\nExecuted as ledger transactions.")
    elif a.cmd == "snapshot":
        print("Snapshot stored for", engine.snapshot(con, a.as_of)); con.commit()
    elif a.cmd == "backfill":
        d = engine.backfill(con, a.steps, a.every); print(f"Stored {len(d)} snapshots, {d[0]} to {d[-1]}")
    elif a.cmd == "montecarlo":
        m = engine.monte_carlo(con, a.portfolio)
        print(f"1-year P&L distribution, {m['n_paths']:,} paths (value ${m['start_value']:,.0f})")
        for p, v in m["percentiles"].items():
            print(f"  p{p:<3}{v * 100:>8.1f}%")
        print(f"  ES(5%) {m['expected_shortfall_5'] * 100:.1f}%   P(loss>10%) {m['prob_loss_10'] * 100:.0f}%   P(loss>20%) {m['prob_loss_20'] * 100:.0f}%")
    elif a.cmd == "optimize":
        o = engine.optimize_min_variance(con, a.portfolio)
        print(f"Volatility {o['current_vol'] * 100:.1f}% -> {o['suggested_vol'] * 100:.1f}%  (converged: {o['success']})")
        for w in o["weights"]:
            print(f"  {w['ticker']:<5}{w['current'] * 100:>7.1f}% -> {w['suggested'] * 100:>6.1f}%")
    elif a.cmd == "export":
        import export_report
        export_report.export(con, a.out)


if __name__ == "__main__":
    main()
