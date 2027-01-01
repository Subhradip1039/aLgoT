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

    # INDSTOCKS_TOKEN must already be available in the process environment.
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
from bse_client import BSECorporateActionError, BSECorporateActionsClient
from indmoney_client import INDmoneyClient, IndmoneyAPIError
from paper_engine import PORTFOLIO_IDS, PaperPortfolioManager
from signal_engine import evaluate_entry_signal, evaluate_exit_signal


DB_PATH = PROJECT_ROOT / "data" / "trading_signals.db"
TEST_SYMBOLS_TABLE = "test_symbols_niftyFLAT"
TEST_SYMBOLS_SCRIPT = "update_test_symbols"
OHLCV_RETENTION_ROWS = 365
MIN_ENTRY_ROWS = 80
CORPORATE_ACTION_MOVE_THRESHOLD = 0.50


def _normalise_ohlcv_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Return persisted lowercase OHLCV columns indexed by ISO date."""
    if frame.empty:
        return frame
    output = frame.reset_index() if frame.index.name == "date" else frame.copy()
    output = output.rename(
        columns={
            "Open": "open", "High": "high", "Low": "low",
            "Close": "close", "Volume": "volume",
        }
    )
    output["date"] = output["date"].astype(str).str[:10]
    output = output[["date", "open", "high", "low", "close", "volume"]]
    for column in ["open", "high", "low", "close", "volume"]:
        output[column] = pd.to_numeric(output[column], errors="coerce")
    return output.dropna().drop_duplicates(subset=["date"]).sort_values("date")


def _apply_price_factor(frame: pd.DataFrame, ex_date: str, price_factor: float) -> pd.DataFrame:
    """Adjust candles before an ex-date for a split/bonus factor."""
    if price_factor <= 0:
        return frame
    output = frame.copy()
    before_ex_date = output["date"] < ex_date
    for column in ["open", "high", "low", "close"]:
        output.loc[before_ex_date, column] = output.loc[before_ex_date, column] / price_factor
    output.loc[before_ex_date, "volume"] = output.loc[before_ex_date, "volume"] * price_factor
    return output


def _corporate_action_adjusted_history(
    db: DatabaseManager,
    bse_client: BSECorporateActionsClient,
    symbol: str,
    raw_history: pd.DataFrame,
) -> tuple[pd.DataFrame, bool]:
    """Detect large moves, verify BSE actions, and adjust the 365-row history."""
    history = _normalise_ohlcv_frame(raw_history)
    if history.empty:
        return history, False

    existing_actions = db.get_ohlcv_corporate_actions(symbol)
    jump = history["close"].pct_change().abs()
    if (jump > 0.20).any():
        print(f"[WARN] {symbol}: detected a single-day move above 20%; review corporate actions")
    large_moves = history["close"].pct_change().abs() > CORPORATE_ACTION_MOVE_THRESHOLD
    if not large_moves.any():
        return history, False

    bse_code = symbol.removeprefix("BSE_")
    anomaly_dates = {
        datetime.strptime(value, "%Y-%m-%d").date()
        for value in history.loc[large_moves, "date"]
    }
    print(f"[WARN] {symbol}: detected a price move above 50%; checking BSE corporate actions")
    try:
        actions = bse_client.get_adjustment_actions(
            bse_code, history["date"].min(), history["date"].max()
        )
    except BSECorporateActionError as exc:
        print(f"[WARN] {symbol}: BSE corporate-action lookup failed: {exc}")
        return history, True

    matched_action = False
    for action in actions:
        action_day = datetime.strptime(action.ex_date, "%Y-%m-%d").date()
        if not any(abs((action_day - anomaly_day).days) <= 5 for anomaly_day in anomaly_dates):
            continue
        matched_action = True
        already_applied = any(
            row["ex_date"] == action.ex_date and row["purpose"] == action.purpose
            for row in existing_actions
        )
        if not already_applied:
            history = _apply_price_factor(history, action.ex_date, action.price_factor)
            db.record_ohlcv_corporate_action(
                symbol, action.ex_date, action.purpose, action.price_factor
            )
            print(
                f"[CORP-ACTION] {symbol}: {action.purpose} on {action.ex_date}; "
                f"adjusted pre-ex-date OHLC by 1/{action.price_factor:.4g} "
                "and volume by the matching share factor"
            )
    unresolved = not matched_action or (history["close"].pct_change().abs() > CORPORATE_ACTION_MOVE_THRESHOLD).any()
    if unresolved:
        print(f"[WARN] {symbol}: no confirmed matching BSE adjustment; suppressing signals for this run")
    return history, unresolved


def sync_history(
    db: DatabaseManager, client: INDmoneyClient, symbols: list[str]
) -> dict[str, pd.DataFrame]:
    """Sync OHLCV history and retain 365 rows.

    The first symbol acts as the batch freshness sentinel. If its persisted
    latest candle is already dated today and it has sufficient history, the
    whole batch is loaded from SQLite without any INDmoney request. Otherwise,
    every symbol in the batch is refreshed; symbols with insufficient history
    use the normal 400-row backfill.
    """
    backfill_symbols: list[str] = []
    delta_groups: dict[str, list[str]] = {}
    current_date = datetime.now().astimezone().strftime("%Y-%m-%d")

    if not symbols:
        return {}

    first_symbol = symbols[0]
    first_existing = db.load_ohlcv_df(first_symbol, limit=OHLCV_RETENTION_ROWS)
    first_last_date = db.get_last_ohlcv_date(first_symbol)
    if (
        first_last_date is not None
        and first_last_date >= current_date
        and len(first_existing) >= MIN_ENTRY_ROWS
    ):
        print(
            f"[DATA] {first_symbol}: latest persisted candle is {first_last_date}; "
            f"skipping INDmoney fetch for all {len(symbols)} symbols"
        )
        return {
            symbol: db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS)
            for symbol in symbols
        }

    for symbol in symbols:
        existing = db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS)
        last_date = db.get_last_ohlcv_date(symbol)
        if last_date is None or len(existing) < MIN_ENTRY_ROWS:
            backfill_symbols.append(symbol)
        else:
            delta_groups.setdefault(last_date, []).append(symbol)

    fetched_frames: dict[str, pd.DataFrame] = {}
    unresolved_corporate_actions: set[str] = set()
    bse_actions = BSECorporateActionsClient()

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
        existing = _normalise_ohlcv_frame(db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS))
        incoming = _normalise_ohlcv_frame(frame)
        # Existing candles in SQLite are already adjusted. Apply the recorded
        # factors only to newly fetched candles before merging them.
        for action in db.get_ohlcv_corporate_actions(symbol):
            incoming = _apply_price_factor(
                incoming, action["ex_date"], float(action["price_factor"])
            )
        combined = pd.concat([existing, incoming], ignore_index=True)
        combined = combined.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        combined, unresolved = _corporate_action_adjusted_history(
            db, bse_actions, symbol, combined
        )
        if unresolved:
            unresolved_corporate_actions.add(symbol)
        combined = combined.tail(OHLCV_RETENTION_ROWS)
        db.upsert_ohlcv(
            symbol,
            combined.set_index("date").rename(
                columns={
                    "open": "Open", "high": "High", "low": "Low",
                    "close": "Close", "volume": "Volume",
                }
            ),
        )
        removed = db.prune_ohlcv(symbol, max_rows=OHLCV_RETENTION_ROWS)
        print(
            f"[DATA] {symbol}: synced {len(combined)} daily candles; "
            f"removed {removed} candles older than the {OHLCV_RETENTION_ROWS}-row limit"
        )

    history = {}
    for symbol in symbols:
        if symbol in unresolved_corporate_actions:
            history[symbol] = pd.DataFrame()
            continue
        history[symbol] = db.load_ohlcv_df(symbol, limit=OHLCV_RETENTION_ROWS)
    return history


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
    # Preserve shared OHLCV history for the scan and every open paper trade.
    history_symbols = sorted(set(symbols) | set(db.get_open_paper_symbols()))
    client.validate_bse_codes(
        [symbol.removeprefix("BSE_") for symbol in history_symbols]
    )
    try:
        market_caps = client.get_market_caps(symbols)
        updated_market_caps = db.update_market_caps(
            table_name, TEST_SYMBOLS_SCRIPT, market_caps
        )
        print(
            f"[INFO] Updated market capitalization for {updated_market_caps} symbols"
        )
    except IndmoneyAPIError as exc:
        print(f"[WARN] Market-cap refresh failed; continuing signal scan: {exc}")
    print("[INFO] Universe validated; running Hybrid 9-21-50 swing scan (no index regime gate)")

    history = sync_history(db, client, history_symbols)
    paper_manager = PaperPortfolioManager(db)
    for portfolio_id in PORTFOLIO_IDS:
        paper_exits = paper_manager.process_automated_exits(history, portfolio_id)
        for paper_exit in paper_exits:
            print(
                f"[PAPER] Auto-closed {paper_exit['symbol']} "
                f"({paper_exit['portfolio_id']}) at exit signal; "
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
