"""Lightweight FastAPI dashboard for the zero-execution EOD swing signal system.

Reads and updates ``data/trading_signals.db`` to review ``NEW`` signals, inspect
9/21/50 EMA charts, and record manual position entries/exits. Does not place
broker orders or modify live market data.

Usage (inside the repository ``.venv``)::

    pip install fastapi uvicorn jinja2 python-multipart
    uvicorn app:app --reload --port 8000
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import uuid
from contextlib import redirect_stdout
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

import pandas as pd
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from db_manager import DatabaseManager
from paper_engine import PORTFOLIO_IDS, PaperPortfolioManager
from signal_engine import compute_indicators

DB_PATH = PROJECT_ROOT / "data" / "trading_signals.db"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
DEFAULT_SCAN_TABLE = "test_symbols_niftyFLAT"
DEFAULT_PORTFOLIO = "NIFTY_500_WORLD"
SQLITE_TABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

app = FastAPI(title="aLgo.T Swing Trading", version="1.0.0")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
action_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dashboard-action")
action_lock = Lock()
action_state: dict[str, dict] = {}


class _ActionOutput:
    """Capture worker stdout in the action state for dashboard polling."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id

    def write(self, text: str) -> int:
        if text:
            with action_lock:
                action_state[self.job_id]["output"] += text
        return len(text)

    def flush(self) -> None:
        return None


def get_db() -> DatabaseManager:
    return DatabaseManager(str(DB_PATH))


def get_paper_manager(portfolio_id: str = DEFAULT_PORTFOLIO) -> PaperPortfolioManager:
    if portfolio_id not in PORTFOLIO_IDS:
        raise HTTPException(status_code=400, detail="Invalid paper portfolio")
    return PaperPortfolioManager(get_db(), portfolio_id)


def _query_all(sql: str, params: tuple = ()) -> list[dict]:
    db = get_db()
    with db.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def _load_symbol_table(portfolio_id: str = DEFAULT_PORTFOLIO) -> list[dict]:
    """Return every persisted row from the configured default symbol table."""
    try:
        rows = _query_all(
            f"""
            WITH ranked_scripts AS (
                SELECT t.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY bse_symbol
                           ORDER BY CASE WHEN UPPER(screener_url) LIKE '%CNX500%' THEN 0 ELSE 1 END,
                                    screener_rank IS NULL, screener_rank, bse_symbol
                       ) AS row_number
                FROM {DEFAULT_SCAN_TABLE} AS t
                WHERE script_name = ? AND status = 'ACTV'
                  AND EXISTS (
                      SELECT 1 FROM paper_portfolio_symbols m
                      WHERE m.portfolio_id = ? AND m.symbol = t.bse_symbol
                  )
            )
            SELECT bse_symbol, company, bse_code, market_cap, status, last_seen, screener_url, screener_rank
                   ,(SELECT signal_type FROM signals_log s WHERE s.symbol = t.bse_symbol
                     AND EXISTS (SELECT 1 FROM paper_portfolio_symbols m
                                 WHERE m.portfolio_id = ? AND m.symbol = t.bse_symbol)
                     ORDER BY s.date DESC, s.signal_id DESC LIMIT 1) AS latest_signal_type
                   ,(SELECT date FROM signals_log s WHERE s.symbol = t.bse_symbol
                     AND EXISTS (SELECT 1 FROM paper_portfolio_symbols m
                                 WHERE m.portfolio_id = ? AND m.symbol = t.bse_symbol)
                     ORDER BY s.date DESC, s.signal_id DESC LIMIT 1) AS latest_signal_date
                   ,(SELECT entry_date FROM positions p WHERE p.symbol = t.bse_symbol
                     AND p.portfolio_id = ?
                     ORDER BY p.entry_date DESC, p.trade_id DESC LIMIT 1) AS latest_buy_date
                   ,(SELECT exit_date FROM positions p WHERE p.symbol = t.bse_symbol
                     AND p.exit_date IS NOT NULL
                     AND p.portfolio_id = ?
                     ORDER BY p.exit_date DESC, p.trade_id DESC LIMIT 1) AS latest_sell_date
                   ,(SELECT entry_date FROM paper_trades p WHERE p.symbol = t.bse_symbol
                     AND p.portfolio_id = ?
                     ORDER BY p.entry_date DESC, p.trade_id DESC LIMIT 1) AS latest_paper_buy_date
                   ,(SELECT exit_date FROM paper_trades p WHERE p.symbol = t.bse_symbol
                     AND p.exit_date IS NOT NULL AND p.portfolio_id = ?
                     ORDER BY p.exit_date DESC, p.trade_id DESC LIMIT 1) AS latest_paper_sell_date
            FROM ranked_scripts AS t
            WHERE row_number = 1
            ORDER BY market_cap IS NULL, market_cap DESC,
                     screener_rank IS NULL, screener_rank, bse_symbol
            """,
            (
                "update_test_symbols",
                portfolio_id,
                portfolio_id,
                portfolio_id,
                portfolio_id,
                portfolio_id,
                portfolio_id,
                portfolio_id,
            ),
        )
        for row in rows:
            events = []
            if row.get("latest_signal_date") and row.get("latest_signal_type"):
                events.append(
                    (row["latest_signal_date"], 1, f"SIGNAL {row['latest_signal_type']}")
                )
            if row.get("latest_buy_date"):
                events.append((row["latest_buy_date"], 2, "BUY"))
            if row.get("latest_sell_date"):
                events.append((row["latest_sell_date"], 2, "SELL"))
            if row.get("latest_paper_buy_date"):
                events.append((row["latest_paper_buy_date"], 3, "PAPER BUY"))
            if row.get("latest_paper_sell_date"):
                events.append((row["latest_paper_sell_date"], 3, "PAPER SELL"))
            if events:
                activity_date, _, activity = max(events, key=lambda event: (event[0], event[1]))
                row["last_activity"] = activity
                row["last_activity_date"] = activity_date
            else:
                row["last_activity"] = "-"
                row["last_activity_date"] = ""
        return rows
    except sqlite3.OperationalError as exc:
        if "no such table:" in str(exc):
            # The table may not exist before the first Screener sync.
            return []
        raise


def _active_universe_count(portfolio_id: str) -> int:
    """Count active constituents belonging to the selected paper portfolio."""
    try:
        rows = _query_all(
            f"""
            SELECT COUNT(DISTINCT t.bse_symbol) AS count
            FROM {DEFAULT_SCAN_TABLE} AS t
            INNER JOIN paper_portfolio_symbols m ON m.symbol = t.bse_symbol
            WHERE t.script_name = 'update_test_symbols'
              AND t.status = 'ACTV'
              AND m.portfolio_id = ?
            """,
            (portfolio_id,),
        )
    except sqlite3.OperationalError as exc:
        if "no such table:" in str(exc):
            # The dashboard is usable before the first Screener sync creates the table.
            return 0
        raise
    return int(rows[0]["count"]) if rows else 0


def _validate_scan_table(table_name: str) -> str:
    """Validate that a requested scan table is an existing SQLite table."""
    table_name = _validate_table_identifier(table_name)

    db = get_db()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=400, detail=f"SQLite table not found: {table_name}")
    return table_name


def _validate_table_identifier(table_name: str) -> str:
    """Validate a SQLite table identifier without requiring it to exist yet."""
    table_name = table_name.strip()
    if not SQLITE_TABLE_NAME.fullmatch(table_name):
        raise HTTPException(
            status_code=400,
            detail="Table name must start with a letter or underscore and contain only letters, numbers, and underscores",
        )
    return table_name


def _finish_action(job_id: str, future: Future) -> None:
    with action_lock:
        job = action_state[job_id]
        job["finished_at"] = datetime.now().isoformat(timespec="seconds")
        if future.cancelled():
            job.update(status="cancelled", message="Action was cancelled")
        elif future.exception() is not None:
            job.update(status="failed", message=str(future.exception()))
        else:
            job.update(status="completed", message="Action completed")


def _start_action(name: str, action) -> str:
    with action_lock:
        if any(job["status"] == "running" for job in action_state.values()):
            raise HTTPException(status_code=409, detail="Another dashboard action is already running")
        job_id = uuid.uuid4().hex
        action_state[job_id] = {
            "id": job_id,
            "name": name,
            "status": "running",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "message": "Action started",
            "output": "",
        }
        def captured_action():
            # Both dashboard actions are user-visible background jobs. Capture
            # their progress so the same floating output window can display it.
            with redirect_stdout(_ActionOutput(job_id)):
                return action()

        future = action_executor.submit(captured_action)
        future.add_done_callback(lambda completed: _finish_action(job_id, completed))
        return job_id


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    status: str = "NEW",
    page: str = "home",
    portfolio: str = DEFAULT_PORTFOLIO,
) -> HTMLResponse:
    valid_statuses = {"NEW", "REVIEWED", "IGNORED", "ALL"}
    selected_status = status.upper() if status.upper() in valid_statuses else "NEW"
    valid_pages = {"home", "scripts", "signals", "paper-open", "paper-closed", "tracked"}
    selected_page = page if page in valid_pages else "home"
    selected_portfolio = portfolio if portfolio in PORTFOLIO_IDS else DEFAULT_PORTFOLIO

    signal_sql = """
        WITH latest_signals AS (
            SELECT s.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.symbol, s.signal_type
                       ORDER BY s.date DESC, s.signal_id DESC
                   ) AS signal_row_number
            FROM signals_log s
        )
        SELECT s.*, u.company_name,
               COALESCE(ps.status, 'NEW') AS portfolio_status
        FROM latest_signals s
        LEFT JOIN universe u ON s.symbol = u.symbol
        LEFT JOIN paper_signal_status ps
          ON ps.signal_id = s.signal_id AND ps.portfolio_id = ?
        WHERE s.signal_row_number = 1
          AND EXISTS (
            SELECT 1 FROM paper_portfolio_symbols m
            WHERE m.portfolio_id = ? AND m.symbol = s.symbol
        )
    """
    signal_params: tuple = (selected_portfolio, selected_portfolio)
    if selected_status != "ALL":
        signal_sql += " AND COALESCE(ps.status, 'NEW') = ?"
        signal_params += (selected_status,)
    signal_sql += " ORDER BY s.date DESC, s.signal_id DESC LIMIT 100"
    signals = _query_all(signal_sql, signal_params)

    open_positions = _query_all(
        """
        SELECT p.*, u.company_name,
               (SELECT close FROM daily_ohlcv d WHERE d.symbol = p.symbol ORDER BY date DESC LIMIT 1) AS last_close
        FROM positions p
        LEFT JOIN universe u ON p.symbol = u.symbol
        WHERE p.state = 'OPEN' AND p.portfolio_id = ?
        ORDER BY p.entry_date DESC, p.trade_id DESC
        """,
        (selected_portfolio,),
    )
    paper_summary = get_paper_manager(selected_portfolio).summary()

    for pos in open_positions:
        last_close = pos.get("last_close")
        entry_price = pos.get("entry_price")
        if last_close is not None and entry_price:
            pos["pnl_pct"] = round(((float(last_close) - float(entry_price)) / float(entry_price)) * 100, 2)
        else:
            pos["pnl_pct"] = None

    new_signal_rows = _query_all(
        """
        WITH latest_signals AS (
            SELECT s.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.symbol, s.signal_type
                       ORDER BY s.date DESC, s.signal_id DESC
                   ) AS signal_row_number
            FROM signals_log s
        )
        SELECT s.signal_type
        FROM latest_signals s
        LEFT JOIN paper_signal_status ps
          ON ps.signal_id = s.signal_id AND ps.portfolio_id = ?
        WHERE s.signal_row_number = 1
          AND COALESCE(ps.status, 'NEW') = 'NEW'
          AND EXISTS (
              SELECT 1 FROM paper_portfolio_symbols m
              WHERE m.portfolio_id = ? AND m.symbol = s.symbol
          )
        """,
        (selected_portfolio, selected_portfolio),
    )
    counts = {
        "new_signals": len(new_signal_rows),
        "new_buy_signals": sum(row["signal_type"] == "ENTRY" for row in new_signal_rows),
        "new_sell_signals": sum(row["signal_type"] != "ENTRY" for row in new_signal_rows),
        "open_positions": len(open_positions),
        "paper_open_positions": len(paper_summary["open_positions"]),
        "active_universe": _active_universe_count(selected_portfolio),
    }

    default_symbol = (
        signals[0]["symbol"]
        if signals
        else (open_positions[0]["symbol"] if open_positions else "")
    )
    default_sl = (
        signals[0]["stop_loss"]
        if signals
        else (open_positions[0]["stop_loss"] if open_positions else None)
    )

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "signals": signals,
            "open_positions": open_positions,
            "paper_summary": paper_summary,
            "counts": counts,
            "selected_status": selected_status,
            "selected_page": selected_page,
            "selected_portfolio": selected_portfolio,
            "portfolio_ids": PORTFOLIO_IDS,
            "default_symbol": default_symbol,
            "default_sl": default_sl,
            "today": datetime.now().strftime("%Y-%m-%d"),
            "scripts": _load_symbol_table(selected_portfolio),
            "selected_world": "NIFTY 200 WORLD" if selected_portfolio == "NIFTY_200_WORLD" else "NIFTY 500 WORLD",
            "default_scan_table": DEFAULT_SCAN_TABLE,
            "token_loaded": bool(os.getenv("INDSTOCKS_TOKEN", "").strip()),
            "action_id": request.query_params.get("action_id", ""),
            "message": request.query_params.get("message", ""),
        },
    )


@app.get("/api/scripts")
def get_scripts(portfolio: str = DEFAULT_PORTFOLIO) -> JSONResponse:
    if portfolio not in PORTFOLIO_IDS:
        raise HTTPException(status_code=400, detail="Invalid paper portfolio")
    return JSONResponse({"scripts": _load_symbol_table(portfolio)})


@app.get("/api/actions/{action_id}")
def get_action_status(action_id: str) -> JSONResponse:
    with action_lock:
        job = action_state.get(action_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Action not found")
        return JSONResponse(job)


@app.post("/actions/sync-screener")
def trigger_screener_sync(
    screener_url: str = Form(""),
    table_name: str = Form(DEFAULT_SCAN_TABLE),
) -> RedirectResponse:
    from update_test_symbols import (
        DB_PATH as SYMBOL_DB_PATH,
        PROFILE_DIR,
        SCREENER_INDEX_URL,
        update_test_symbols,
    )

    index_url = screener_url.strip() or SCREENER_INDEX_URL
    parsed_url = urlparse(index_url)
    if parsed_url.scheme != "https" or not (
        parsed_url.hostname == "screener.in"
        or parsed_url.hostname == "www.screener.in"
        or (parsed_url.hostname and parsed_url.hostname.endswith(".screener.in"))
    ):
        raise HTTPException(status_code=400, detail="Screener URL must use the screener.in domain over HTTPS")
    selected_table = _validate_table_identifier(table_name)
    job_id = _start_action(
        "screener_sync",
        lambda: update_test_symbols(
            index_url,
            SYMBOL_DB_PATH,
            PROFILE_DIR,
            selected_table,
        ),
    )
    return RedirectResponse(url=f"/?action_id={job_id}", status_code=303)


@app.post("/actions/run-daily")
def trigger_daily_run(table_name: str = Form(DEFAULT_SCAN_TABLE)) -> RedirectResponse:
    from run_daily import run_pipeline

    if not os.getenv("INDSTOCKS_TOKEN", "").strip():
        raise HTTPException(status_code=400, detail="Load INDmoney token before starting the daily scan")
    selected_table = _validate_scan_table(table_name)
    job_id = _start_action(
        "daily_run",
        lambda: run_pipeline(auto_track_paper=False, table_name=selected_table),
    )
    return RedirectResponse(url=f"/?action_id={job_id}", status_code=303)


@app.post("/paper/buy")
def paper_buy(
    signal_id: int | None = Form(None),
    symbol: str = Form(...),
    company_name: str = Form(""),
    qty: int = Form(...),
    entry_date: str = Form(...),
    entry_price: float = Form(...),
    stop_loss: float = Form(...),
    portfolio: str = Form(DEFAULT_PORTFOLIO),
) -> RedirectResponse:
    try:
        get_paper_manager(portfolio).buy(
            signal_id, symbol.strip(), company_name.strip() or None, qty,
            entry_date.strip(), entry_price, stop_loss,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url=f"/?portfolio={portfolio}&message=Paper+buy+executed+in+virtual+wallet", status_code=303)


@app.post("/paper/sell/{trade_id}")
def paper_sell(
    trade_id: int,
    exit_date: str = Form(...),
    exit_price: float = Form(...),
    exit_reason: str = Form("MANUAL_EXIT"),
    portfolio: str = Form(DEFAULT_PORTFOLIO),
) -> RedirectResponse:
    try:
        get_paper_manager(portfolio).sell(trade_id, exit_date.strip(), exit_price, exit_reason.strip() or "MANUAL_EXIT")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url=f"/?page=paper-open&portfolio={portfolio}&message=Paper+sell+executed+in+virtual+wallet", status_code=303)


@app.post("/paper/reset")
def paper_reset(confirm: str = Form(""), portfolio: str = Form(DEFAULT_PORTFOLIO)) -> RedirectResponse:
    if confirm != "RESET":
        raise HTTPException(status_code=400, detail="Type RESET to confirm wallet reset")
    get_paper_manager(portfolio).reset()
    return RedirectResponse(url=f"/?portfolio={portfolio}&message=Paper+portfolio+reset+to+Rs+500000", status_code=303)


@app.get("/api/paper/summary")
def paper_summary(portfolio: str = DEFAULT_PORTFOLIO) -> JSONResponse:
    return JSONResponse(get_paper_manager(portfolio).summary())


@app.post("/settings/indmoney-token")
def import_indmoney_token(
    indmoney_token: str = Form(""),
    load_token: bool = Form(False),
) -> RedirectResponse:
    if not load_token:
        raise HTTPException(status_code=400, detail="Confirm the token import checkbox first")
    token = indmoney_token.strip()
    if not token:
        raise HTTPException(status_code=400, detail="INDmoney token is required")
    os.environ["INDSTOCKS_TOKEN"] = token
    return RedirectResponse(url="/?message=INDmoney+token+loaded+in+server+memory", status_code=303)


@app.get("/api/chart/{symbol}")
def get_chart_data(symbol: str, limit: int = 365) -> JSONResponse:
    limit = max(1, min(limit, 365))
    db = get_db()
    df = db.load_ohlcv_df(symbol, limit=max(limit + 60, 180))
    if df.empty:
        raise HTTPException(status_code=404, detail=f"No OHLCV data found for {symbol}")

    df = compute_indicators(df).tail(limit).copy()
    records = []
    for _, row in df.iterrows():
        records.append(
            {
                "date": str(row["date"]),
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
                "volume": int(row["volume"]),
                "ema9": round(float(row["ema9"]), 2) if pd.notna(row["ema9"]) else None,
                "ema21": round(float(row["ema21"]), 2) if pd.notna(row["ema21"]) else None,
                "ema50": round(float(row["ema50"]), 2) if pd.notna(row["ema50"]) else None,
            }
        )
    signals = _query_all(
        """
        SELECT date, signal_type, close_price, reason
        FROM signals_log
        WHERE symbol = ?
        ORDER BY date ASC, signal_id ASC
        LIMIT 100
        """,
        (symbol,),
    )
    return JSONResponse({"symbol": symbol, "candles": records, "signals": signals})


@app.post("/signals/{signal_id}/status")
def update_signal_status(
    signal_id: int,
    status: str = Form(...),
    portfolio: str = Form(DEFAULT_PORTFOLIO),
) -> RedirectResponse:
    target = status.upper()
    if target not in {"NEW", "REVIEWED", "IGNORED"}:
        raise HTTPException(status_code=400, detail="Invalid signal status")
    get_paper_manager(portfolio)
    db = get_db()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO paper_signal_status (portfolio_id, signal_id, status, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(portfolio_id, signal_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (portfolio, signal_id, target, datetime.now().strftime("%Y-%m-%d")),
        )
        conn.commit()
    return RedirectResponse(url=f"/?page=signals&status={target}&portfolio={portfolio}", status_code=303)


@app.post("/positions/open")
def open_manual_position(
    signal_id: int | None = Form(None),
    symbol: str = Form(...),
    entry_date: str = Form(...),
    entry_price: float = Form(...),
    stop_loss: float = Form(...),
    portfolio: str = Form(DEFAULT_PORTFOLIO),
) -> RedirectResponse:
    db = get_db()
    get_paper_manager(portfolio)
    db.open_position(symbol.strip(), entry_date.strip(), float(entry_price), float(stop_loss), portfolio)
    if signal_id is not None:
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO paper_signal_status (portfolio_id, signal_id, status, updated_at)
                VALUES (?, ?, 'REVIEWED', ?)
                ON CONFLICT(portfolio_id, signal_id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (portfolio, signal_id, datetime.now().strftime("%Y-%m-%d")),
            )
            conn.commit()
    return RedirectResponse(url=f"/?portfolio={portfolio}", status_code=303)


@app.post("/positions/{trade_id}/close")
def close_manual_position(
    trade_id: int,
    exit_date: str = Form(...),
    exit_price: float = Form(...),
    portfolio: str = Form(DEFAULT_PORTFOLIO),
) -> RedirectResponse:
    db = get_db()
    get_paper_manager(portfolio)
    db.close_position(trade_id, exit_date.strip(), float(exit_price), portfolio)
    return RedirectResponse(url=f"/?page=tracked&portfolio={portfolio}", status_code=303)
