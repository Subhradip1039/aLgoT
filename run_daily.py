"""Run the end-of-day Hybrid 9-21-50 swing signal scan for the BSE universe.

This script is the production orchestrator for the zero-execution signal-only
workflow. It:

1. Loads only rows marked ``ACTV`` in the selected symbol table from SQLite into
   the active trading universe; ``INACTV`` rows are excluded from the scan.
2. Validates the BSE security codes against INDmoney's equity instrument master.
3. Fetches daily OHLCV candles from INDmoney (up to 400 rows for initial
   backfill, or incremental delta candles for existing symbols) and stores
   them in ``data/trading_signals.db``, retaining the newest 365 candles per
   symbol.
4. Evaluates exits for existing open positions, then evaluates new Hybrid
   9-21-50 swing entries directly across the liquid Nifty 200 universe without
   an index regime gate.
5. Logs any generated signals and prints a per-symbol status report.

The entry scan requires at least 80 candles and applies all five Hybrid
9-21-50 rules: a close above a flat/rising 50 EMA, 9 > 21 > 50 EMA alignment,
close within 3% of the 9 EMA and within 15% of the 60-day high, a 3-day 9-EMA
pullback followed by a bullish reclaim, and volume at least 1.5x the 20-day
volume average. The entry stop-loss is the tighter of 5% below close or 1.5%
below the 21 EMA. Exit processing requires at least 60 candles and retains the
stop-loss, two-close 9-EMA trailing exit, and high-volume 21-EMA breakdown.
Missing history, invalid symbols, API failures, or missing credentials fail
closed by suppressing new entries. A close move above 20% in one day is
reported for corporate-action review.

This is a signal generator with a zero-execution virtual paper portfolio: it
does not place broker orders. Open paper trades are evaluated and auto-closed
after each successful history sync; the legacy ``positions`` table is only
updated when callers explicitly invoke ``run_pipeline(auto_track_paper=True)``.

Example::

    # INDSTOCKS_TOKEN must already be available in py3_env.
    export INDSTOCKS_TOKEN="<IND_TOKEN>"
    python run_daily.py
    python run_daily.py --table-name test_symbols_niftyFLAT
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from db_manager import DatabaseManager
from indmoney_client import INDmoneyClient
from paper_engine import PaperPortfolioManager
from signal_engine import evaluate_entry_signal, evaluate_exit_signal


DB_PATH = PROJECT_ROOT / "data" / "trading_signals.db"
TEST_SYMBOLS_TABLE = "test_symbols_niftyFLAT"
TEST_SYMBOLS_SCRIPT = "update_test_symbols"
OHLCV_RETENTION_ROWS = 365
MIN_ENTRY_ROWS = 80


def sync_history(
    db: DatabaseManager, client: INDmoneyClient, symbols: list[str]
) -> dict[str, pd.DataFrame]:
    """Sync daily OHLCV history (incremental delta or 400-row backfill) and retain 365 rows."""
    backfill_symbols: list[str] = []
    delta_groups: dict[str, list[str]] = {}

    for symbol in symbols:
        existing = db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS)
        last_date = db.get_last_ohlcv_date(symbol)
        if last_date is None or len(existing) < MIN_ENTRY_ROWS:
            backfill_symbols.append(symbol)
        else:
            delta_groups.setdefault(last_date, []).append(symbol)

    fetched_frames: dict[str, pd.DataFrame] = {}

    # 1. Full 400-candle backfill for new or incomplete symbols
    for start in range(0, len(backfill_symbols), client.MAX_HISTORICAL_CODES):
        batch = backfill_symbols[start : start + client.MAX_HISTORICAL_CODES]
        fetched_frames.update(client.fetch_daily_history(batch, minimum_rows=400))

    # 2. Incremental delta fetch for symbols already stored in SQLite
    now = datetime.now().astimezone()
    for last_date, group_symbols in delta_groups.items():
        # Include a 5-day overlap buffer to catch late exchange adjustments
        start_dt = datetime.strptime(last_date, "%Y-%m-%d").astimezone() - timedelta(days=5)
        for start in range(0, len(group_symbols), client.MAX_HISTORICAL_CODES):
            batch = group_symbols[start : start + client.MAX_HISTORICAL_CODES]
            candles_map = client.get_historical_candles(batch, start_dt, now)
            for code, candles in candles_map.items():
                if not candles:
                    fetched_frames[code] = pd.DataFrame()
                    continue
                frame = pd.DataFrame(candles).rename(
                    columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
                )
                frame["date"] = (
                    pd.to_datetime(frame["ts"], unit="s", utc=True)
                    .dt.tz_convert("Asia/Kolkata")
                    .dt.strftime("%Y-%m-%d")
                )
                frame = frame[["date", "Open", "High", "Low", "Close", "Volume"]]
                for col in ["Open", "High", "Low", "Close", "Volume"]:
                    frame[col] = pd.to_numeric(frame[col], errors="coerce")
                frame = frame.dropna().drop_duplicates(subset=["date"]).sort_values("date")
                frame["Volume"] = frame["Volume"].astype(int)
                fetched_frames[code] = frame.set_index("date")

    for symbol, frame in fetched_frames.items():
        if frame.empty:
            print(f"[WARN] No new historical candles returned for {symbol}")
            continue
        jump = frame["Close"].pct_change().abs()
        if (jump > 0.20).any():
            print(f"[WARN] {symbol}: detected a single-day move above 20%; review corporate actions")
        db.upsert_ohlcv(symbol, frame)
        removed = db.prune_ohlcv(symbol, max_rows=OHLCV_RETENTION_ROWS)
        print(
            f"[DATA] {symbol}: synced {len(frame)} daily candles; "
            f"removed {removed} candles older than the {OHLCV_RETENTION_ROWS}-row limit"
        )

    return {
        symbol: db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS)
        for symbol in symbols
    }


def add_symbol(signal: dict | None, symbol: str) -> dict | None:
    if signal is None:
        return None
    signal["symbol"] = symbol
    return signal


def _db_compatible_signal(signal: dict) -> dict:
    """Ensure signal keys remain compatible with DatabaseManager.log_signal()."""
    payload = dict(signal)
    payload.setdefault("ema20", payload.get("ema9"))
    payload.setdefault("ema50", payload.get("ema21"))
    payload.setdefault("ema200", payload.get("ema50"))
    return payload


def run_pipeline(
    auto_track_paper: bool = False,
    table_name: str = TEST_SYMBOLS_TABLE,
) -> None:
    """Execute one complete daily Hybrid 9-21-50 swing scan.

    Args:
        auto_track_paper: When ``True``, open a paper position for each new
            entry and close matching open positions on exit signals. The normal
            script entry point keeps this ``False`` so signal generation does
            not change paper-position state implicitly.
        table_name: SQLite table containing the active Screener symbol list.
            Defaults to ``test_symbols_niftyFLAT``.
    """
    db = DatabaseManager(str(DB_PATH))
    count = db.ingest_test_symbols(table_name, TEST_SYMBOLS_SCRIPT)
    print(f"[INFO] Loaded {count} ACTV BSE symbols from SQLite {table_name} table")

    symbols = db.get_active_universe(sector_type="TEST_BSE")
    if not symbols:
        print("[WARN] No active test symbols found")
        return

    client = INDmoneyClient()
    client.validate_bse_codes([symbol.removeprefix("BSE_") for symbol in symbols])
    print("[INFO] Universe validated; running Hybrid 9-21-50 swing scan (no index regime gate)")

    history = sync_history(db, client, symbols)
    paper_manager = PaperPortfolioManager(db)
    paper_exits = paper_manager.process_automated_exits(history)
    for paper_exit in paper_exits:
        print(
            f"[PAPER] Auto-closed {paper_exit['symbol']} at exit signal; "
            f"realized P&L ₹{paper_exit['pnl']:.2f}"
        )
    open_positions = db.get_open_positions()
    open_by_symbol = {position["symbol"]: position for position in open_positions}
    generated_signals: list[dict] = []
    entry_statuses: list[dict] = []

    for symbol, position in open_by_symbol.items():
        frame = history.get(symbol, pd.DataFrame())
        signal = add_symbol(
            evaluate_exit_signal(frame, float(position["stop_loss"])) if not frame.empty else None,
            symbol,
        )
        if signal:
            db.log_signal(_db_compatible_signal(signal))
            generated_signals.append(signal)
            if auto_track_paper:
                db.close_position(position["trade_id"], signal["date"], signal["close_price"])

    for symbol in symbols:
        frame = history.get(symbol, pd.DataFrame())
        last_close = round(float(frame.iloc[-1]["close"]), 2) if not frame.empty else None

        if symbol in open_by_symbol:
            entry_statuses.append(
                {
                    "symbol": symbol,
                    "status": "OPEN_POSITION",
                    "close_price": last_close,
                    "reason": "Entry scan skipped because this symbol already has an open position",
                }
            )
            continue
        if len(frame) < MIN_ENTRY_ROWS:
            entry_statuses.append(
                {
                    "symbol": symbol,
                    "status": "INSUFFICIENT_DATA",
                    "close_price": last_close,
                    "reason": f"Only {len(frame)} candles available; at least {MIN_ENTRY_ROWS} are required",
                }
            )
            continue

        signal = add_symbol(evaluate_entry_signal(frame), symbol)
        if signal:
            db.log_signal(_db_compatible_signal(signal))
            generated_signals.append(signal)
            entry_statuses.append(
                {
                    "symbol": symbol,
                    "status": "ENTRY_TRIGGERED",
                    "close_price": signal["close_price"],
                    "reason": signal["reason"],
                }
            )
            if auto_track_paper:
                db.open_position(symbol, signal["date"], signal["close_price"], signal["stop_loss"])
        else:
            entry_statuses.append(
                {
                    "symbol": symbol,
                    "status": "NO_ENTRY",
                    "close_price": last_close,
                    "reason": "One or more Hybrid 9-21-50 entry conditions were not satisfied",
                }
            )

    print("")
    print(f"=== EOD Swing Scan Complete ({datetime.now().strftime('%Y-%m-%d %H:%M')}) ===")
    print("")
    print("=== Entry Status By Symbol ===")
    status_columns = ["symbol", "status", "close_price", "reason"]
    print(pd.DataFrame(entry_statuses)[status_columns].to_string(index=False))
    if not generated_signals:
        print("No new ENTRY or EXIT signals triggered today.")
    else:
        columns = ["date", "symbol", "signal_type", "close_price", "stop_loss", "reason"]
        print(pd.DataFrame(generated_signals)[columns].to_string(index=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the end-of-day Hybrid 9-21-50 swing signal scan."
    )
    parser.add_argument(
        "--table-name",
        default=TEST_SYMBOLS_TABLE,
        help=f"SQLite symbol table to scan (default: {TEST_SYMBOLS_TABLE})",
    )
    args = parser.parse_args()
    run_pipeline(table_name=args.table_name, auto_track_paper=False)
