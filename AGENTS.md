# Agent instructions

## Project purpose

- This repository is a local, zero-execution end-of-day signal system for Indian equities.
- The production flow is: Screener.in index constituents -> SQLite symbol table -> INDmoney historical OHLCV -> EMA-based signal evaluation -> console output and manual Jupyter review.
- Treat `data/trading_signals.db` as the persisted source of truth for universe data, candles, signals, and paper/manual positions.
- This project generates signals only. Do not add broker order placement or change the system into an auto-trading workflow without an explicit request.

## Repository map

- `run_daily.py` is the orchestrator. It accepts `--table-name` (default `test_symbols_niftyFLAT`), loads only `ACTV` symbols from that SQLite table, validates BSE codes, fetches history, evaluates the Hybrid 9-21-50 entries/exits, logs signals, and optionally updates paper positions. The current strategy intentionally omits a separate Nifty 50 regime gate.
- `src/signal_engine.py` contains the pure technical-indicator and entry/exit rules. Keep it independent of network, SQLite, browser automation, and display code.
- `src/db_manager.py` owns SQLite schema creation, symbol-table synchronization, OHLCV upserts and 365-row per-symbol retention, signal logging, legacy position state changes, and the virtual paper wallet/trade/ledger tables.
- `src/paper_engine.py` owns zero-execution paper-trading delivery charges, XIRR, atomic wallet buy/sell/reset operations, automated exit handling, and portfolio KPI aggregation. Paper trades are separate from the legacy manual `positions` table.
- `src/indmoney_client.py` is a read-only INDmoney/INDstocks HTTP client. Preserve its retry/error behavior and the `INDSTOCKS_TOKEN` environment-variable boundary.
- `src/export_screener.py` is an interactive, headed Playwright scraper for the Screener.in results table and writes `src/modified_paul_asset_screener.csv`.
- `src/update_test_symbols.py` is a headless Playwright scraper that reads a configurable Screener index URL and writes a configurable SQLite table (default `test_symbols_niftyFLAT`) with `ACTV`/`INACTV` symbol status. The user may choose any universe size by selecting the corresponding table.
- `notebooks/01_daily_review.ipynb` is for reviewing `NEW` signals, charting 9/21/50 EMAs and stop-loss levels, and recording manual review/position actions. Do not put production logic in the notebook.
- `docs/design_trade.md`, `docs/logic_trade-v3.md`, and `docs/indmoney-api-docs.md` document intended strategy, operations, and API contracts. Check the implementation against these documents when changing behavior, and call out discrepancies instead of silently broadening scope.

## Implementation conventions

- Use Python 3.10+ syntax already present in the codebase (`from __future__ import annotations`, built-in generics, and `|` unions). Keep imports and modules simple; there is no package/build configuration or test suite in the repository.
- Use `pathlib.Path` for repository-relative paths. `run_daily.py` resolves paths from `PROJECT_ROOT`; preserve this so commands work from any current directory.
- Keep DataFrame OHLCV contracts explicit: persisted frames use lowercase `date, open, high, low, close, volume`; the INDmoney client temporarily receives API-style `Open, High, Low, Close, Volume` before the database layer normalizes data.
- Preserve symbol conventions: stored BSE symbols are `BSE_<security_id>`, while the symbol tables store the unprefixed string in `bse_code` and track `ACTV`/`INACTV` status.
- Keep database writes parameterized and idempotent. Preserve primary keys, unique constraints, `INSERT ... ON CONFLICT`, and `INSERT OR IGNORE` behavior unless a schema migration is explicitly designed.
- Keep signal dictionaries compatible with `DatabaseManager.log_signal()` and the output columns in `run_daily.py`. Add migrations and update all consumers when changing the schema or signal contract.
- Preserve fail-closed behavior: insufficient history, API failures, invalid symbols, or missing credentials must suppress new entries rather than create guesses.
- Preserve the minimum-history, retention, and corporate-action safeguards. The current pipeline fetches up to 400 rows, retains the newest 365 candles per symbol, requires at least 80 rows for entries and 60 for exits, and warns on an absolute single-day close move above 20%.
- When a close move above 50% is detected, `run_daily.py` checks BSE security-wise corporate actions. Confirmed split/bonus/sub-division actions adjust pre-ex-date OHLC prices and volumes in the retained history exactly once; failed or ambiguous lookups remain unadjusted and suppress signals for that symbol during the run.
- Do not commit access tokens, browser profiles, cookies, generated databases, or other credentials. Read `INDSTOCKS_TOKEN` from the environment; never hard-code it or print it.
- Do not edit `src/screener_chrome_profile/` or use the stored browser session for unrelated tasks. Interactive Screener login belongs only in `src/export_screener.py`.

## Strategy invariants

- Entry evaluation requires all five `logic_trade-v3.md` conditions: close above a flat/rising 50 EMA, 9 > 21 > 50 EMA alignment, close no more than 3% above the 9 EMA and within 15% of the 60-day high, a recent 3-day 9-EMA pullback followed by a bullish reclaim, and volume at least 1.5x the 20-day volume average.
- Entry stop-loss is `max(close * 0.95, ema21 * 0.985)`.
- Exit evaluation must retain stop-loss breach, two consecutive closes below the 9 EMA, and a high-volume close below the 21 EMA.
- The current 9-21-50 strategy intentionally omits a separate Nifty 50 regime gate; exits remain independent of entry conditions.
- Paper-trading state is isolated in `paper_portfolios`, `paper_portfolio_symbols`, `paper_signal_status`, `paper_trades`, and `paper_ledger`; `paper_wallet` remains a compatibility table for the original default portfolio. The daily pipeline syncs shared OHLCV history, then evaluates open paper trades per portfolio; this does not place broker orders. The existing `auto_track_paper` flag continues to control legacy `positions` updates and remains `False` for the normal entry point.

## Commands and verification

- Use the repository virtual environment when available: `./.venv/bin/python` (the VS Code setting selects a venv). If it is unavailable, use `python3`.
- Compile-check Python changes with `./.venv/bin/python -m compileall run_daily.py src` (or the equivalent `python3` command).
- There is no configured pytest command or test directory. For behavior changes, add focused tests if practical; otherwise run a small offline smoke test against pure functions in `src/signal_engine.py` and report that external API/browser/database integration was not exercised.
- Do not run the live pipeline, Screener scraper, or INDmoney requests merely to validate a code edit: they require credentials/network access and can alter the SQLite database or generated CSVs. Run them only when the user explicitly asks and understands those side effects.
- For notebook changes, preserve valid JSON, keep the notebook as a review layer, and do not edit a user-provided read-only snapshot. Validate notebook JSON with `python3 -m json.tool notebooks/01_daily_review.ipynb` when the file itself changes.

## Change workflow

1. Read the relevant implementation and the matching design/API documentation before changing behavior.
2. Make the smallest change in the owning layer; avoid duplicating signal, persistence, or API logic in callers/notebooks.
3. Update documentation or CSV/schema consumers when a contract changes.
4. Run the narrowest safe verification, then compile-check all affected Python files.
5. Summarize changed files, commands run, and any checks not run because they require credentials, network access, browser login, or mutate the database.
