"""
One-shot demo: build the database from the SQL files, back-fill risk snapshots (so the trend and
alert features have history), and print the full report.

    python run_demo.py                  # in-memory, prints report (~40 s)
    python run_demo.py --keep           # also writes portfolio_risk.db for ad-hoc SQL / the CLI
    python run_demo.py --fast           # skip back-fill and the Python simulations (~10 s)
    python run_demo.py --out report.txt # also save the report to a file
"""
import argparse
import os
import time

import engine
import report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", action="store_true", help=f"persist the database to {engine.DEFAULT_DB}")
    ap.add_argument("--fast", action="store_true", help="skip snapshot back-fill and advanced analytics")
    ap.add_argument("--snapshots", type=int, default=13, help="number of historical risk snapshots (default 13)")
    ap.add_argument("--every", type=int, default=10, help="trading days between snapshots (default 10)")
    ap.add_argument("--out", help="also write the report to this file")
    args = ap.parse_args()

    path = engine.DEFAULT_DB if args.keep else ":memory:"
    if args.keep and os.path.exists(path):
        os.remove(path)
    t0 = time.time()
    con = engine.connect(path)
    engine.build(con)
    if not args.fast:
        engine.backfill(con, steps=args.snapshots, every=args.every)
    text = report.render(con, advanced=not args.fast)
    print(text)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
        print(f"Report written to {args.out}")
    if args.keep:
        con.commit()
        print(f"Database written to {path}")
    print(f"Done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
