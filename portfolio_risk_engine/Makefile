.PHONY: seed demo fast test export db clean

seed:      ## regenerate synthetic data (seed_data.sql)
	python generate_data.py

demo:      ## full report incl. snapshots, what-if, Monte Carlo, optimiser (~40 s)
	python run_demo.py --keep

fast:      ## core report only (~10 s)
	python run_demo.py --fast

test:      ## 38 tests, SQL results cross-checked against numpy
	python -m unittest discover -s tests -v

db:        ## build portfolio_risk.db for the CLI
	python risk_cli.py init

export: db ## HTML report + charts + CSVs in ./export
	python risk_cli.py backfill && python risk_cli.py export --out export

clean:
	rm -rf portfolio_risk.db export __pycache__ tests/__pycache__
