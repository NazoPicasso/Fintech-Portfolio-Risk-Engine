"""
Test-suite for the Portfolio Risk Engine. Run from the project root:

    python -m unittest discover -s tests -v

Key strategy: every SQL-computed statistic is cross-checked against an independent numpy
implementation, and every trigger / workflow is exercised on a fresh in-memory database.
"""
import collections
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import engine  # noqa: E402

LOOKBACK = 252


def fresh():
    con = engine.connect(":memory:")
    engine.build(con)
    return con


class Base(unittest.TestCase):
    """Builds the database once per class (building takes ~1 s)."""
    @classmethod
    def setUpClass(cls):
        cls.con = fresh()
        px = collections.defaultdict(dict)
        for a, d, p in cls.con.execute("SELECT asset_id, price_date, close FROM prices ORDER BY price_date"):
            px[a][d] = p
        cls.px = px
        cls.dates = sorted(px[1])[-(LOOKBACK + 1):]
        cls.asset_ids = [r[0] for r in cls.con.execute("SELECT asset_id FROM assets WHERE asset_class <> 'Cash' ORDER BY asset_id")]
        cls.R = np.array([[px[i][d2] / px[i][d1] - 1 for d1, d2 in zip(cls.dates[:-1], cls.dates[1:])] for i in cls.asset_ids])
        cls.hold = collections.defaultdict(dict)
        for pid, aid, q in cls.con.execute("SELECT portfolio_id, asset_id, quantity FROM holdings"):
            cls.hold[pid][aid] = q

    def port_values(self, pid):
        return np.array([sum(q * self.px[a][d] for a, q in self.hold[pid].items()) for d in self.dates])


class TestSetup(Base):
    def test_five_portfolios_all_scored(self):
        rows = self.con.execute("SELECT risk_score, risk_band FROM v_risk_score").fetchall()
        self.assertEqual(len(rows), 5)
        for score, band in rows:
            self.assertTrue(0 <= score <= 100)
            self.assertIn(band, ("LOW", "MODERATE", "HIGH", "EXTREME"))

    def test_score_ordering_is_sensible(self):
        s = dict(self.con.execute("SELECT name, risk_score FROM v_risk_score").fetchall())
        self.assertLess(s["Conservative Income"], s["Balanced Core"])
        self.assertLess(s["Balanced Core"], s["Growth Tilt"])
        self.assertGreater(s["Crypto Heavy"], max(v for k, v in s.items() if k != "Crypto Heavy"))

    def test_weights_sum_to_one(self):
        for pid, tot in self.con.execute("SELECT portfolio_id, SUM(weight) FROM v_positions GROUP BY portfolio_id"):
            self.assertAlmostEqual(tot, 1.0, places=9)

    def test_clean_data_quality(self):
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM v_data_quality").fetchone()[0], 0)

    def test_targets_sum_to_one(self):
        for pid, tot in self.con.execute("SELECT portfolio_id, SUM(target_weight) FROM target_allocations GROUP BY portfolio_id"):
            self.assertAlmostEqual(tot, 1.0, places=9)


class TestStatisticsAgainstNumpy(Base):
    def test_correlation_matrix(self):
        C = np.corrcoef(self.R)
        sql = {(a, b): c for a, b, c in self.con.execute("SELECT a_id, b_id, corr FROM v_cov_full")}
        for i, ai in enumerate(self.asset_ids):
            for j, bj in enumerate(self.asset_ids):
                self.assertAlmostEqual(sql[(ai, bj)], C[i, j], places=9)

    def test_portfolio_volatility_and_risk_shares(self):
        cov = np.cov(self.R) * 252
        for pid in self.hold:
            pos = {r[0]: r[1] for r in self.con.execute("SELECT asset_id, weight FROM v_positions WHERE portfolio_id=?", (pid,))}
            w = np.array([pos.get(i, 0.0) for i in self.asset_ids])
            vol = float(np.sqrt(w @ cov @ w))
            self.assertAlmostEqual(self.con.execute("SELECT vol_ann FROM v_portfolio_vol WHERE portfolio_id=?", (pid,)).fetchone()[0], vol, places=9)
            shares = self.con.execute("SELECT SUM(risk_share) FROM v_risk_contribution WHERE portfolio_id=?", (pid,)).fetchone()[0]
            self.assertAlmostEqual(shares, 1.0, places=9)

    def test_var_cvar_drawdown_sharpe(self):
        for pid in self.hold:
            V = self.port_values(pid)
            r = V[1:] / V[:-1] - 1
            n = len(r)
            s = np.sort(r)
            k95, k99 = max(1, int(n * 0.05)), max(1, int(n * 0.01))
            tail = self.con.execute("SELECT var95, cvar95, var99, cvar99 FROM v_portfolio_tail WHERE portfolio_id=?", (pid,)).fetchone()
            for got, exp in zip(tail, (-s[k95 - 1], -s[:k95].mean(), -s[k99 - 1], -s[:k99].mean())):
                self.assertAlmostEqual(got, exp, places=9)
            ann = (V[-1] / V[0]) ** (252 / n) - 1
            vol = r.std(ddof=1) * np.sqrt(252)
            perf = self.con.execute("SELECT ann_return, ann_vol_hist, sharpe, max_drawdown, current_drawdown FROM v_portfolio_perf WHERE portfolio_id=?", (pid,)).fetchone()
            dd = V / np.maximum.accumulate(V) - 1
            for got, exp in zip(perf, (ann, vol, (ann - 0.04) / vol, dd.min(), dd[-1])):
                self.assertAlmostEqual(got, exp, places=9)

    def test_beta_to_benchmark(self):
        bench = self.con.execute("SELECT asset_id FROM assets WHERE is_benchmark=1").fetchone()[0]
        bi = self.asset_ids.index(bench)
        cov = np.cov(self.R)
        for pid in self.hold:
            pos = {r[0]: r[1] for r in self.con.execute("SELECT asset_id, weight FROM v_positions WHERE portfolio_id=?", (pid,))}
            w = np.array([pos.get(i, 0.0) for i in self.asset_ids])
            beta = (w @ cov[:, bi]) / cov[bi, bi]
            self.assertAlmostEqual(self.con.execute("SELECT beta FROM v_portfolio_beta WHERE portfolio_id=?", (pid,)).fetchone()[0], beta, places=9)

    def test_rolling_correlation_matches_numpy(self):
        bench = self.con.execute("SELECT asset_id FROM assets WHERE is_benchmark=1").fetchone()[0]
        btc = self.con.execute("SELECT asset_id FROM assets WHERE ticker='BTC'").fetchone()[0]
        got = self.con.execute("SELECT roll_corr FROM v_rolling_corr WHERE asset_id=? AND price_date=?", (btc, self.dates[-1])).fetchone()[0]
        x, y = self.R[self.asset_ids.index(btc)][-60:], self.R[self.asset_ids.index(bench)][-60:]
        self.assertAlmostEqual(got, np.corrcoef(x, y)[0, 1], places=9)


class TestStressAndLimits(Base):
    def test_stress_matches_manual_calculation(self):
        # Equity crash: Stock -30%, Crypto -50%, Bond +3%, Commodity +5%, Cash 0
        shock = {"Stock": -0.30, "Crypto": -0.50, "Bond": 0.03, "Commodity": 0.05, "Cash": 0.0}
        for pid in self.hold:
            exp = sum(v * shock[c] for c, v in self.con.execute("SELECT asset_class, mkt_value FROM v_positions WHERE portfolio_id=?", (pid,)))
            got = self.con.execute("SELECT pnl FROM v_stress_summary WHERE portfolio_id=? AND scenario='Equity crash'", (pid,)).fetchone()[0]
            self.assertAlmostEqual(got, exp, places=6)

    def test_sector_shock_beats_class_shock(self):
        # Tech sell-off: Technology -30% (sector) overrides Stock -8% (class); XOM falls only 8%
        rows = dict(self.con.execute("SELECT ticker, shock FROM v_stress_detail WHERE portfolio_id=5 AND scenario='Tech sell-off'"))
        self.assertAlmostEqual(rows["NVDA"], -0.30)
        self.assertAlmostEqual(rows["JPM"], -0.08)

    def test_limit_status_logic(self):
        for _, util, status in self.con.execute("SELECT metric, utilisation, status FROM v_limit_breaches"):
            if util > 1:
                self.assertEqual(status, "BREACH")
            elif util >= 0.8:
                self.assertEqual(status, "WARN")
            else:
                self.assertEqual(status, "OK")

    def test_known_flags_present(self):
        flags = {(r[0], r[1]) for r in self.con.execute("SELECT portfolio_id, flag FROM v_diversification_flags")}
        self.assertIn((4, "Crypto overweight"), flags)
        self.assertIn((5, "Single-asset concentration"), flags)
        self.assertIn((5, "Sector concentration"), flags)
        self.assertIn((3, "Missing asset class"), flags)
        self.assertNotIn((1, "Crypto overweight"), flags)

    def test_attribution_sums_to_portfolio_change(self):
        for pid in self.hold:
            pnl = self.con.execute("SELECT SUM(pnl) FROM v_attribution WHERE portfolio_id=?", (pid,)).fetchone()[0]
            V = self.port_values(pid)
            d0 = self.dates[-1 - 63]
            v0 = sum(q * self.px[a][d0] for a, q in self.hold[pid].items())
            self.assertAlmostEqual(pnl, V[-1] - v0, places=4)


class TestLedgerTriggers(unittest.TestCase):
    def setUp(self):
        self.con = fresh()

    def holding(self, pid, ticker):
        return self.con.execute("""SELECT h.quantity, h.avg_cost FROM holdings h JOIN assets a USING (asset_id)
                                   WHERE h.portfolio_id=? AND a.ticker=?""", (pid, ticker)).fetchone()

    def test_buy_updates_weighted_average_cost(self):
        q0, c0 = self.holding(1, "AAPL")
        engine.add_trade(self.con, 1, "AAPL", "BUY", 10, price=c0 * 2)
        q1, c1 = self.holding(1, "AAPL")
        self.assertAlmostEqual(q1, q0 + 10)
        self.assertAlmostEqual(c1, (q0 * c0 + 10 * c0 * 2) / (q0 + 10))

    def test_sell_books_realised_pnl_and_keeps_avg_cost(self):
        q0, c0 = self.holding(1, "AAPL")
        engine.add_trade(self.con, 1, "AAPL", "SELL", 5, price=c0 + 20)
        q1, c1 = self.holding(1, "AAPL")
        self.assertAlmostEqual(q1, q0 - 5)
        self.assertAlmostEqual(c1, c0)
        self.assertAlmostEqual(self.con.execute("SELECT SUM(pnl) FROM realized_pnl").fetchone()[0], 5 * 20)

    def test_oversell_rejected(self):
        q0, _ = self.holding(1, "AAPL")
        with self.assertRaises(Exception) as cm:
            engine.add_trade(self.con, 1, "AAPL", "SELL", q0 + 1)
        self.assertIn("Insufficient", str(cm.exception))

    def test_selling_everything_removes_holding(self):
        q0, _ = self.holding(1, "AAPL")
        engine.add_trade(self.con, 1, "AAPL", "SELL", q0)
        self.assertIsNone(self.holding(1, "AAPL"))

    def test_new_position_created_by_buy(self):
        self.assertIsNone(self.holding(1, "SOL"))
        engine.add_trade(self.con, 1, "SOL", "BUY", 10)
        self.assertAlmostEqual(self.holding(1, "SOL")[0], 10)


class TestRebalancing(unittest.TestCase):
    def setUp(self):
        self.con = fresh()

    def test_on_target_portfolios_do_not_trade(self):
        for pid in (1, 2):
            self.assertEqual(engine.rebalance_trades(self.con, pid), [])

    def test_apply_reaches_targets_and_conserves_value(self):
        for pid in (3, 4, 5):
            v0 = self.con.execute("SELECT total_value FROM v_portfolio_value WHERE portfolio_id=?", (pid,)).fetchone()[0]
            engine.apply_rebalance(self.con, pid)
            v1 = self.con.execute("SELECT total_value FROM v_portfolio_value WHERE portfolio_id=?", (pid,)).fetchone()[0]
            self.assertAlmostEqual(v0, v1, places=4)
            for cls, drift in self.con.execute("SELECT asset_class, drift FROM v_class_allocation WHERE portfolio_id=?", (pid,)):
                self.assertAlmostEqual(drift, 0.0, places=6)
            self.assertEqual(engine.rebalance_trades(self.con, pid), [])   # idempotent

    def test_what_if_does_not_modify_live_database(self):
        before = self.con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        rows, trades = engine.what_if_rebalance(self.con, 5)
        self.assertGreater(len(trades), 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], before)

    def test_what_if_reduces_risk_for_concentrated_portfolios(self):
        for pid in (4, 5):
            rows, _ = engine.what_if_rebalance(self.con, pid)
            score = next(r for r in rows if r[0] == "Risk score")
            self.assertLess(score[2], score[1])

    def test_new_positions_use_least_correlated_asset(self):
        picks = {(p, c): t for p, c, t in self.con.execute("SELECT portfolio_id, asset_class, ticker FROM v_open_pick")}
        self.assertEqual(picks[(5, "Bond")], "AGG")


class TestAsOfSnapshotsAlerts(unittest.TestCase):
    def setUp(self):
        self.con = fresh()

    def test_as_of_changes_prices_and_restores(self):
        latest = engine.get_as_of(self.con)
        v_latest = self.con.execute("SELECT total_value FROM v_portfolio_value WHERE portfolio_id=1").fetchone()[0]
        engine.set_as_of(self.con, "2026-09-30")
        self.assertEqual(engine.get_as_of(self.con), "2026-09-30")
        v_past = self.con.execute("SELECT total_value FROM v_portfolio_value WHERE portfolio_id=1").fetchone()[0]
        self.assertNotAlmostEqual(v_past, v_latest, places=2)
        engine.set_as_of(self.con, None)
        self.assertEqual(engine.get_as_of(self.con), latest)

    def test_snapshot_stores_one_row_per_portfolio_and_is_idempotent(self):
        engine.snapshot(self.con, "2026-09-30")
        engine.snapshot(self.con, "2026-09-30")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM risk_snapshots").fetchone()[0], 5)
        self.assertIsNone(self.con.execute("SELECT as_of_date FROM engine_state").fetchone()[0])  # restored

    def test_backfill_dates_ascending(self):
        dates = engine.backfill(self.con, steps=3, every=10)
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM risk_snapshots").fetchone()[0], 5 * len(dates))

    def test_alert_triggers_fire_on_band_change_and_spike(self):
        ins = "INSERT INTO risk_snapshots (as_of_date, portfolio_id, risk_score, risk_band) VALUES (?, 1, ?, ?)"
        self.con.execute(ins, ("2026-01-01", 15.0, "LOW"))
        self.con.execute(ins, ("2026-01-08", 15.5, "LOW"))          # no alert
        self.con.execute(ins, ("2026-01-15", 45.0, "HIGH"))         # band up + spike
        self.con.execute(ins, ("2026-01-22", 66.0, "EXTREME"))      # band up + spike + extreme
        self.con.execute(ins, ("2026-01-29", 30.0, "MODERATE"))     # band down
        types = collections.Counter(r[0] for r in self.con.execute("SELECT alert_type FROM risk_alerts"))
        self.assertEqual(types["BAND_UP"], 2)
        self.assertEqual(types["SCORE_SPIKE"], 2)
        self.assertEqual(types["EXTREME_RISK"], 1)
        self.assertEqual(types["BAND_DOWN"], 1)

    def test_band_alerts_are_debounced(self):
        ins = "INSERT INTO risk_snapshots (as_of_date, portfolio_id, risk_score, risk_band) VALUES (?, 1, ?, ?)"
        self.con.execute(ins, ("2026-01-01", 39.9, "MODERATE"))
        self.con.execute(ins, ("2026-01-08", 40.1, "HIGH"))         # crosses the edge by 0.2 pts: ignored
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM risk_alerts").fetchone()[0], 0)

    def test_price_shock_raises_band_alert_end_to_end(self):
        """Append a crash to BTC and ETH after a snapshot, snapshot again, expect an alert for Crypto Heavy."""
        engine.snapshot(self.con)
        last = engine.get_as_of(self.con)
        import datetime
        d = datetime.date.fromisoformat(last)
        new_dates = []
        while len(new_dates) < 5:
            d += datetime.timedelta(days=1)
            if d.weekday() < 5:
                new_dates.append(d.isoformat())
        for aid, in self.con.execute("SELECT asset_id FROM assets").fetchall():
            px = self.con.execute("SELECT close FROM prices WHERE asset_id=? AND price_date=?", (aid, last)).fetchone()[0]
            cls = self.con.execute("SELECT asset_class FROM assets WHERE asset_id=?", (aid,)).fetchone()[0]
            for k, nd in enumerate(new_dates, start=1):
                f = {"Crypto": 0.85 ** k, "Stock": 0.97 ** k}.get(cls, 1.0)
                self.con.execute("INSERT INTO prices VALUES (?, ?, ?)", (aid, nd, px * f))
        engine.snapshot(self.con)
        self.assertEqual(engine.get_as_of(self.con), new_dates[-1])
        spikes = self.con.execute("SELECT COUNT(*) FROM risk_alerts WHERE alert_type IN ('SCORE_SPIKE','BAND_UP')").fetchone()[0]
        self.assertGreaterEqual(spikes, 1)


class TestDataQuality(unittest.TestCase):
    def setUp(self):
        self.con = fresh()

    def checks(self):
        return {r[0] for r in self.con.execute("SELECT check_name FROM v_data_quality")}

    def test_detects_bad_targets(self):
        self.con.execute("UPDATE target_allocations SET target_weight = target_weight + 0.1 WHERE portfolio_id=1 AND asset_class='Cash'")
        self.assertIn("TARGET_SUM", self.checks())

    def test_detects_extreme_return(self):
        aid = self.con.execute("SELECT asset_id FROM assets WHERE ticker='AAPL'").fetchone()[0]
        last = engine.get_as_of(self.con)
        self.con.execute("UPDATE prices SET close = close * 2 WHERE asset_id=? AND price_date=?", (aid, last))
        self.assertIn("EXTREME_RETURN", self.checks())

    def test_detects_stale_and_missing_prices(self):
        aid = self.con.execute("SELECT asset_id FROM assets WHERE ticker='JNJ'").fetchone()[0]
        last = engine.get_as_of(self.con)
        self.con.execute("DELETE FROM prices WHERE asset_id=? AND price_date=?", (aid, last))
        found = self.checks()
        self.assertIn("STALE_PRICE", found)
        self.assertIn("MISSING_PRICES", found)

    def test_detects_holding_without_price(self):
        self.con.execute("INSERT INTO assets (asset_id, ticker, name, asset_class, sector) VALUES (99, 'NEW', 'New Asset', 'Stock', 'Technology')")
        self.con.execute("INSERT INTO holdings VALUES (1, 99, 5, 10)")
        self.assertIn("NO_PRICE", self.checks())


class TestPythonAnalytics(Base):
    def test_monte_carlo_sane(self):
        m = engine.monte_carlo(self.con, 4, n_paths=8000)
        p = m["percentiles"]
        self.assertLess(p[1], p[5]); self.assertLess(p[5], p[50]); self.assertLess(p[50], p[95])
        low = engine.monte_carlo(self.con, 1, n_paths=8000)
        self.assertGreater(m["prob_loss_10"], low["prob_loss_10"])
        self.assertGreater(m["expected_shortfall_5"] * -1, low["expected_shortfall_5"] * -1)

    def test_monte_carlo_reproducible(self):
        a = engine.monte_carlo(self.con, 2, n_paths=2000, seed=1)
        b = engine.monte_carlo(self.con, 2, n_paths=2000, seed=1)
        self.assertEqual(a["percentiles"], b["percentiles"])

    def test_optimizer_respects_constraints_and_lowers_variance(self):
        for pid in (3, 5):
            o = engine.optimize_min_variance(self.con, pid, band=0.10, asset_cap=0.30)
            self.assertTrue(o["success"])
            self.assertAlmostEqual(sum(w["suggested"] for w in o["weights"]), 1.0, places=6)
            self.assertLessEqual(o["suggested_vol"], o["current_vol"] + 1e-9)
            for w in o["weights"]:
                if w["asset_class"] != "Cash":
                    self.assertLessEqual(w["suggested"], 0.30 + 1e-6)


if __name__ == "__main__":
    unittest.main()
