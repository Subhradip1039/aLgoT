# Hybrid 9-21-50 Swing Signal Dashboard

A local, zero-execution end-of-day signal system for Indian equities.

## What it does

- Fetches Screener.in index constituents into a configurable SQLite symbol table.
- Fetches historical OHLCV data from INDmoney/INDstocks.
- Evaluates the Hybrid 9-21-50 EMA entry and exit rules.
- Shows signals, charts, volume, and paper-review actions in a FastAPI dashboard.

This project generates signals only. It does not place broker orders.

## Requirements

- Python 3.10+
- Python virtual environment at `.venv` (preferred for local runs and cron)
- An INDmoney/INDstocks token in `INDSTOCKS_TOKEN`
- A Screener.in login session for constituent scraping, when required

Install the Python dependencies in the repository virtual environment:

```bash
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python -m playwright install chromium
```

## Run the dashboard

```bash
export INDSTOCKS_TOKEN="<your-token>"
./.venv/bin/python -m uvicorn app:app --reload --port 8000
```

Open <http://127.0.0.1:8000/>.

To start or restart the dashboard in the background using the repository
virtual environment:

```bash
./restart_scaffold.sh
tail -f uvicorn.log
```

The script uses `./.venv/bin/python -m uvicorn`, writes output to
`uvicorn.log`, and stops any existing dashboard process before starting a new
one. It exits with an explanatory error if `.venv/bin/python` is unavailable.

The default symbol table is `test_symbols_niftyFLAT`. The dashboard also lets
you select another existing table or synchronize a different Screener index.

## Run the daily scan

```bash
./.venv/bin/python run_daily.py --table-name test_symbols_niftyFLAT
```

`INDSTOCKS_TOKEN` expires daily in the current operating setup. Refresh it
before the scheduled scan and load it from a protected, Git-ignored runtime
environment file (for example, `.env.runtime`); the dashboard token form keeps
the token only in the server process and does not update cron's environment.
For cron, use absolute paths and load the runtime file before invoking
`./.venv/bin/python`.

The SQLite database is intentionally local and ignored by Git. Create or use
`data/trading_signals.db` locally before running the dashboard or scan.

## Project documentation

- `docs/logic_trade-v3.md` — authoritative strategy logic
- `docs/design_trade.md` — system design and operations
- `AGENTS.md` — repository implementation guidance
