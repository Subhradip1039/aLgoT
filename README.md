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
- Conda environment (the development environment is named `py3_env`)
- An INDmoney/INDstocks token in `INDSTOCKS_TOKEN`
- A Screener.in login session for constituent scraping, when required

Install the Python dependencies in the active environment:

```bash
pip install fastapi uvicorn jinja2 python-multipart pandas numpy requests playwright
playwright install chromium
```

## Run the dashboard

```bash
conda activate py3_env
export INDSTOCKS_TOKEN="<your-token>"
uvicorn app:app --reload --port 8000
```

Open <http://127.0.0.1:8000/>.

The default symbol table is `test_symbols_niftyFLAT`. The dashboard also lets
you select another existing table or synchronize a different Screener index.

## Run the daily scan

```bash
python run_daily.py --table-name test_symbols_niftyFLAT
```

The SQLite database is intentionally local and ignored by Git. Create or use
`data/trading_signals.db` locally before running the dashboard or scan.

## Project documentation

- `docs/logic_trade-v3.md` — authoritative strategy logic
- `docs/design_trade.md` — system design and operations
- `AGENTS.md` — repository implementation guidance
