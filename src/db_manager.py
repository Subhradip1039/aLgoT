"""SQLite persistence layer for the daily equity-signal workflow.

This module owns the project's database schema and all database operations used
by the production pipeline.  It stores the trading universe, configurable
Screener.in symbol-table snapshots, daily OHLCV candles, generated signals, and
paper-position state in ``data/trading_signals.db`` by default.

Key responsibilities:

* create the required tables and indexes when the database is first opened;
* synchronize Screener symbol snapshots while retaining historical rows as
  ``ACTV`` or ``INACTV`` instead of deleting them;
* load only active symbols into the current trading universe;
* upsert OHLCV data idempotently and retain the newest 365 candles per symbol;
* record signals and manage manual or paper-position state.

All writes are parameterized and use SQLite conflict handling so repeated daily
runs update existing records safely.  This module does not fetch market data,
evaluate strategy rules, place broker orders, or perform browser automation;
those responsibilities belong to the pipeline and their respective modules.
"""

import os
import re
import sqlite3
from datetime import datetime
import pandas as pd

from paper_engine import INITIAL_CAPITAL


class DatabaseManager:
    """Provide schema creation and persistence operations for the signal system."""

    def __init__(self, db_path: str = "data/trading_signals.db"):
        self.db_path = db_path
        db_directory = os.path.dirname(self.db_path)
        if db_directory:
            os.makedirs(db_directory, exist_ok=True)
        self.init_db()

    def get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.executescript(
                """
                CREATE TABLE IF NOT EXISTS universe (
                    symbol TEXT PRIMARY KEY,
                    company_name TEXT,
                    sector_type TEXT DEFAULT 'NON_FIN',
                    roce REAL,
                    roe REAL,
                    peg REAL,
                    added_date TEXT,
                    is_active INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS daily_ohlcv (
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL,
                    PRIMARY KEY (symbol, date)
                );

                CREATE TABLE IF NOT EXISTS signals_log (
                    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    close_price REAL NOT NULL,
                    ema20 REAL,
                    ema50 REAL,
                    ema200 REAL,
                    stop_loss REAL,
                    reason TEXT,
                    status TEXT DEFAULT 'NEW',
                    UNIQUE(date, symbol, signal_type)
                );

                CREATE TABLE IF NOT EXISTS positions (
                    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    entry_date TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    exit_date TEXT,
                    exit_price REAL,
                    state TEXT DEFAULT 'OPEN'
                );

                CREATE TABLE IF NOT EXISTS paper_wallet (
                    wallet_id INTEGER PRIMARY KEY CHECK (wallet_id = 1),
                    initial_capital REAL NOT NULL DEFAULT 500000.00,
                    available_cash REAL NOT NULL DEFAULT 500000.00,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS paper_portfolios (
                    portfolio_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL UNIQUE,
                    initial_capital REAL NOT NULL DEFAULT 500000.00,
                    available_cash REAL NOT NULL DEFAULT 500000.00,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS paper_portfolio_symbols (
                    portfolio_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (portfolio_id, symbol),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_portfolios(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_signal_status (
                    portfolio_id TEXT NOT NULL,
                    signal_id INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('NEW', 'REVIEWED', 'IGNORED')),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (portfolio_id, signal_id)
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_id INTEGER,
                    symbol TEXT NOT NULL,
                    company_name TEXT,
                    qty INTEGER NOT NULL CHECK (qty > 0),
                    entry_date TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    buy_turnover REAL NOT NULL,
                    buy_charges REAL NOT NULL,
                    net_buy_cost REAL NOT NULL,
                    exit_date TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    sell_turnover REAL,
                    sell_charges REAL,
                    net_sell_proceeds REAL,
                    realized_pnl REAL,
                    return_pct REAL,
                    portfolio_id TEXT NOT NULL DEFAULT 'NIFTY_500_WORLD',
                    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED'))
                );

                CREATE TABLE IF NOT EXISTS paper_ledger (
                    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    txn_date TEXT NOT NULL,
                    txn_type TEXT NOT NULL CHECK (txn_type IN ('DEPOSIT', 'BUY_DEBIT', 'SELL_CREDIT', 'RESET')),
                    trade_id INTEGER,
                    symbol TEXT,
                    portfolio_id TEXT NOT NULL DEFAULT 'NIFTY_500_WORLD',
                    amount REAL NOT NULL,
                    balance_after REAL NOT NULL,
                    notes TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_paper_trades_status ON paper_trades(status, symbol);
                CREATE INDEX IF NOT EXISTS idx_paper_trades_portfolio ON paper_trades(portfolio_id, status);
                CREATE INDEX IF NOT EXISTS idx_paper_ledger_date ON paper_ledger(txn_date);

                CREATE TABLE IF NOT EXISTS ohlcv_corporate_actions (
                    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    ex_date TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    price_factor REAL NOT NULL,
                    applied_at TEXT NOT NULL,
                    UNIQUE(symbol, ex_date, purpose)
                );

                CREATE TABLE IF NOT EXISTS test_symbols (
                    script_name TEXT NOT NULL,
                    bse_symbol TEXT NOT NULL,
                    company TEXT NOT NULL,
                    bse_code TEXT NOT NULL,
                    added_date TEXT NOT NULL,
                    PRIMARY KEY (script_name, bse_symbol)
                );

                CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_date ON daily_ohlcv(symbol, date);
                CREATE INDEX IF NOT EXISTS idx_signals_date ON signals_log(date);
                """
            )
            now = datetime.now().strftime("%Y-%m-%d")
            cursor.execute(
                """
                INSERT OR IGNORE INTO paper_portfolios
                (portfolio_id, display_name, initial_capital, available_cash, updated_at)
                SELECT 'NIFTY_500_WORLD', 'NIFTY_500_WORLD', initial_capital, available_cash, updated_at
                FROM paper_wallet WHERE wallet_id = 1
                """
            )
            cursor.execute(
                """
                INSERT OR IGNORE INTO paper_portfolios
                (portfolio_id, display_name, initial_capital, available_cash, updated_at)
                VALUES ('NIFTY_200_WORLD', 'NIFTY_200_WORLD', ?, ?, ?)
                """,
                (INITIAL_CAPITAL, INITIAL_CAPITAL, now),
            )
            cursor.execute(
                """
                INSERT OR IGNORE INTO paper_signal_status
                (portfolio_id, signal_id, status, updated_at)
                SELECT 'NIFTY_500_WORLD', signal_id, status, ?
                FROM signals_log
                WHERE status IN ('NEW', 'REVIEWED', 'IGNORED')
                """,
                (now,),
            )
            for table_name in ("paper_trades", "paper_ledger", "positions"):
                columns = {
                    column["name"]
                    for column in cursor.execute(f"PRAGMA table_info({table_name})").fetchall()
                }
                if "portfolio_id" not in columns:
                    cursor.execute(
                        f"ALTER TABLE {table_name} ADD COLUMN portfolio_id TEXT "
                        "NOT NULL DEFAULT 'NIFTY_500_WORLD'"
                    )
            screener_tables = cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'test_symbols_%'"
            ).fetchall()
            for table_row in screener_tables:
                screener_table = table_row["name"]
                columns = {
                    column["name"]
                    for column in cursor.execute(
                        f"PRAGMA table_info({self._validate_table_name(screener_table)})"
                    ).fetchall()
                }
                if "screener_rank" not in columns:
                    cursor.execute(
                        f"ALTER TABLE {self._validate_table_name(screener_table)} "
                        "ADD COLUMN screener_rank INTEGER"
                    )
                if "market_cap" not in columns:
                    cursor.execute(
                        f"ALTER TABLE {self._validate_table_name(screener_table)} "
                        "ADD COLUMN market_cap REAL"
                    )
                if "market_cap_updated_at" not in columns:
                    cursor.execute(
                        f"ALTER TABLE {self._validate_table_name(screener_table)} "
                        "ADD COLUMN market_cap_updated_at TEXT"
                    )
            for table_row in screener_tables:
                screener_table = self._validate_table_name(table_row["name"])
                cursor.execute(
                    f"""
                    INSERT OR IGNORE INTO paper_portfolio_symbols
                    (portfolio_id, symbol, source_url, updated_at)
                    SELECT CASE
                             WHEN UPPER(screener_url) LIKE '%CNX200%' THEN 'NIFTY_200_WORLD'
                             WHEN UPPER(screener_url) LIKE '%CNX500%' THEN 'NIFTY_500_WORLD'
                           END,
                           bse_symbol, screener_url, COALESCE(last_seen, ?)
                    FROM {screener_table}
                    WHERE status = 'ACTV'
                      AND (UPPER(screener_url) LIKE '%CNX200%' OR UPPER(screener_url) LIKE '%CNX500%')
                    """,
                    (now,),
                )
            cursor.execute(
                """
                INSERT OR IGNORE INTO paper_wallet
                (wallet_id, initial_capital, available_cash, updated_at)
                VALUES (1, ?, ?, ?)
                """,
                (INITIAL_CAPITAL, INITIAL_CAPITAL, now),
            )
            cursor.execute(
                """
                INSERT OR IGNORE INTO paper_portfolios
                (portfolio_id, display_name, initial_capital, available_cash, updated_at)
                SELECT 'NIFTY_500_WORLD', 'NIFTY_500_WORLD', initial_capital, available_cash, updated_at
                FROM paper_wallet WHERE wallet_id = 1
                """
            )
            if cursor.execute("SELECT 1 FROM paper_ledger LIMIT 1").fetchone() is None:
                cursor.execute(
                    """
                    INSERT INTO paper_ledger
                    (txn_date, txn_type, amount, balance_after, notes)
                    VALUES (?, 'DEPOSIT', ?, ?, 'Initial virtual paper-trading capital')
                    """,
                    (now, -INITIAL_CAPITAL, INITIAL_CAPITAL),
                )
            for portfolio_id in ("NIFTY_500_WORLD", "NIFTY_200_WORLD"):
                if cursor.execute(
                    "SELECT 1 FROM paper_ledger WHERE portfolio_id = ? LIMIT 1",
                    (portfolio_id,),
                ).fetchone() is None:
                    cursor.execute(
                        """
                        INSERT INTO paper_ledger
                        (txn_date, txn_type, portfolio_id, amount, balance_after, notes)
                        VALUES (?, 'DEPOSIT', ?, ?, ?, 'Initial virtual paper-trading capital')
                        """,
                        (now, portfolio_id, -INITIAL_CAPITAL, INITIAL_CAPITAL),
                    )
            conn.commit()

    def ingest_screener_csv(self, csv_path: str = "data/screener_export.csv", sector_type: str = "NON_FIN") -> int:
        if not os.path.exists(csv_path):
            raise FileNotFoundError(f"Screener CSV not found at {csv_path}")

        df = pd.read_csv(csv_path)
        df.columns = [c.strip() for c in df.columns]

        symbol_col = next((c for c in df.columns if c.lower() in ["nse code", "symbol", "ticker"]), None)
        name_col = next((c for c in df.columns if c.lower() in ["name", "company name"]), None)

        if not symbol_col:
            raise ValueError("CSV must contain an 'NSE Code' or 'Symbol' column from Screener.in.")

        today = datetime.now().strftime("%Y-%m-%d")
        active_symbols = []

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE universe SET is_active = 0 WHERE sector_type = ?", (sector_type,))

            for _, row in df.iterrows():
                raw_sym = str(row[symbol_col]).strip()
                if not raw_sym or raw_sym.lower() == "nan":
                    continue
                nse_symbol = raw_sym if raw_sym.endswith(".NS") else f"{raw_sym}.NS"
                comp_name = str(row[name_col]).strip() if name_col else raw_sym
                roce = float(row.get("ROCE %", row.get("Return on capital employed", 0)) or 0)
                roe = float(row.get("ROE %", row.get("Return on equity", 0)) or 0)
                peg = float(row.get("PEG Ratio", 0) or 0)

                cursor.execute(
                    """
                    INSERT INTO universe (symbol, company_name, sector_type, roce, roe, peg, added_date, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(symbol) DO UPDATE SET
                        company_name = excluded.company_name,
                        sector_type = excluded.sector_type,
                        roce = excluded.roce,
                        roe = excluded.roe,
                        peg = excluded.peg,
                        is_active = 1
                    """,
                    (nse_symbol, comp_name, sector_type, roce, roe, peg, today),
                )
                active_symbols.append(nse_symbol)
            conn.commit()
        return len(active_symbols)

    def get_active_universe(self, sector_type: str | None = None) -> list[str]:
        with self.get_connection() as conn:
            if sector_type:
                rows = conn.execute(
                    "SELECT symbol FROM universe WHERE is_active = 1 AND sector_type = ? ORDER BY symbol",
                    (sector_type,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT symbol FROM universe WHERE is_active = 1 ORDER BY symbol"
                ).fetchall()
            return [r["symbol"] for r in rows]

    def upsert_test_symbols(self, rows: list[dict], script_name: str) -> int:
        """Persist scraped BSE symbols without removing prior symbols."""
        today = datetime.now().strftime("%Y-%m-%d")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            saved = 0
            for row in rows:
                company = str(row.get("company", "")).strip()
                bse_code = str(row.get("bse_code", "")).strip()
                if not company or not bse_code or bse_code.lower() == "nan":
                    continue
                bse_symbol = f"BSE_{bse_code}"
                cursor.execute(
                    """
                    INSERT INTO test_symbols
                    (script_name, bse_symbol, company, bse_code, added_date)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(script_name, bse_symbol) DO UPDATE SET
                        company = excluded.company,
                        bse_code = excluded.bse_code
                    """,
                    (script_name, bse_symbol, company, bse_code, today),
                )
                saved += 1
            conn.commit()
        return saved

    @staticmethod
    def _validate_table_name(table_name: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
            raise ValueError(
                "Table name must start with a letter or underscore and contain "
                "only letters, numbers, and underscores"
            )
        return table_name

    def upsert_screener_symbols(
        self,
        table_name: str,
        screener_url: str,
        rows: list[dict],
        script_name: str,
    ) -> int:
        """Upsert a Screener snapshot while retaining inactive historical rows."""
        table_name = self._validate_table_name(table_name)
        today = datetime.now().strftime("%Y-%m-%d")
        screener_url_upper = screener_url.upper()
        portfolio_id = (
            "NIFTY_200_WORLD" if "CNX200" in screener_url_upper
            else "NIFTY_500_WORLD" if "CNX500" in screener_url_upper
            else None
        )
        with self.get_connection() as conn:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {table_name} (
                    script_name TEXT NOT NULL,
                    screener_url TEXT NOT NULL,
                    bse_symbol TEXT NOT NULL,
                    company TEXT NOT NULL,
                    bse_code TEXT NOT NULL,
                    market_cap REAL,
                    market_cap_updated_at TEXT,
                    screener_rank INTEGER,
                    status TEXT NOT NULL CHECK (status IN ('ACTV', 'INACTV')),
                    added_date TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY (script_name, screener_url, bse_symbol)
                )
                """
            )
            columns = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if "screener_rank" not in columns:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN screener_rank INTEGER")
            if "market_cap" not in columns:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN market_cap REAL")
            if "market_cap_updated_at" not in columns:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN market_cap_updated_at TEXT")
            if portfolio_id:
                conn.execute(
                    "DELETE FROM paper_portfolio_symbols WHERE portfolio_id = ? AND source_url = ?",
                    (portfolio_id, screener_url),
                )
            conn.execute(
                f"""
                UPDATE {table_name}
                SET status = 'INACTV'
                WHERE script_name = ? AND screener_url = ?
                """,
                (script_name, screener_url),
            )

            saved = 0
            for row in rows:
                company = str(row.get("company", "")).strip()
                bse_code = str(row.get("bse_code", "")).strip()
                if not company or not bse_code or bse_code.lower() == "nan":
                    continue
                bse_symbol = f"BSE_{bse_code}"
                conn.execute(
                    f"""
                    INSERT INTO {table_name}
                    (script_name, screener_url, bse_symbol, company, bse_code,
                     screener_rank, status, added_date, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, 'ACTV', ?, ?)
                    ON CONFLICT(script_name, screener_url, bse_symbol) DO UPDATE SET
                        company = excluded.company,
                        bse_code = excluded.bse_code,
                        screener_rank = excluded.screener_rank,
                        status = 'ACTV',
                        last_seen = excluded.last_seen
                    """,
                    (
                        script_name,
                        screener_url,
                        bse_symbol,
                        company,
                        bse_code,
                        row.get("screener_rank"),
                        today,
                        today,
                    ),
                )
                if portfolio_id:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO paper_portfolio_symbols
                        (portfolio_id, symbol, source_url, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (portfolio_id, bse_symbol, screener_url, today),
                    )
                saved += 1
            conn.commit()
        return saved

    def get_existing_screener_symbols(self, table_name: str) -> set[str]:
        """Return BSE symbols already present in a Screener symbol table."""
        table_name = self._validate_table_name(table_name)
        with self.get_connection() as conn:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()
            if table_exists is None:
                return set()
            rows = conn.execute(f"SELECT bse_symbol FROM {table_name}").fetchall()
        return {str(row["bse_symbol"]) for row in rows}

    def update_market_caps(
        self,
        table_name: str,
        script_name: str,
        market_caps: dict[str, float],
    ) -> int:
        """Persist INDmoney market caps for active rows in a Screener table."""
        table_name = self._validate_table_name(table_name)
        today = datetime.now().strftime("%Y-%m-%d")
        with self.get_connection() as conn:
            updated = 0
            for symbol, market_cap in market_caps.items():
                cursor = conn.execute(
                    f"""
                    UPDATE {table_name}
                    SET market_cap = ?, market_cap_updated_at = ?
                    WHERE script_name = ? AND status = 'ACTV' AND bse_symbol = ?
                    """,
                    (market_cap, today, script_name, symbol),
                )
                updated += cursor.rowcount
            conn.commit()
        return updated

    def ingest_test_symbols(
        self, table_name: str, script_name: str = "update_test_symbols"
    ) -> int:
        """Load durable BSE symbols into the active trading universe."""
        table_name = self._validate_table_name(table_name)
        with self.get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT bse_symbol, MAX(company) AS company, MIN(screener_rank) AS screener_rank
                FROM {table_name}
                WHERE script_name = ? AND status = 'ACTV'
                GROUP BY bse_symbol
                ORDER BY screener_rank IS NULL, screener_rank, bse_symbol
                """,
                (script_name,),
            ).fetchall()

        today = datetime.now().strftime("%Y-%m-%d")
        with self.get_connection() as conn:
            # The selected table is the source of truth for the current scan.
            # Keep historical rows in the symbol table, but do not let symbols
            # from an older snapshot enter this run's active universe.
            conn.execute("UPDATE universe SET is_active = 0 WHERE sector_type = 'TEST_BSE'")
            conn.executemany(
                """
                INSERT INTO universe
                (symbol, company_name, sector_type, added_date, is_active)
                VALUES (?, ?, 'TEST_BSE', ?, 1)
                ON CONFLICT(symbol) DO UPDATE SET
                    company_name = excluded.company_name,
                    sector_type = excluded.sector_type,
                    added_date = excluded.added_date,
                    is_active = 1
                """,
                [(row["bse_symbol"], row["company"], today) for row in rows],
            )
            conn.commit()
        return len(rows)

    def get_open_positions(self) -> list[dict]:
        with self.get_connection() as conn:
            rows = conn.execute("SELECT * FROM positions WHERE state = 'OPEN'").fetchall()
            return [dict(r) for r in rows]

    def get_open_paper_symbols(self) -> list[str]:
        """Return distinct symbols requiring paper-exit history evaluation."""
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT symbol
                FROM paper_trades
                WHERE status = 'OPEN'
                ORDER BY symbol
                """
            ).fetchall()
        return [row["symbol"] for row in rows]

    def get_last_ohlcv_date(self, symbol: str) -> str | None:
        with self.get_connection() as conn:
            row = conn.execute("SELECT MAX(date) AS max_date FROM daily_ohlcv WHERE symbol = ?", (symbol,)).fetchone()
            return row["max_date"] if row and row["max_date"] else None

    def upsert_ohlcv(self, symbol: str, df: pd.DataFrame) -> int:
        if df.empty:
            return 0
        records = [
            (
                symbol,
                str(idx)[:10],
                round(float(row["Open"]), 2),
                round(float(row["High"]), 2),
                round(float(row["Low"]), 2),
                round(float(row["Close"]), 2),
                int(row["Volume"]),
            )
            for idx, row in df.iterrows()
            if pd.notna(row["Close"]) and row["Volume"] > 0
        ]
        with self.get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO daily_ohlcv (symbol, date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, date) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume
                """,
                records,
            )
            conn.commit()
        return len(records)

    def load_ohlcv_df(self, symbol: str, limit: int = 400) -> pd.DataFrame:
        with self.get_connection() as conn:
            query = """
                SELECT date, open, high, low, close, volume
                FROM daily_ohlcv
                WHERE symbol = ?
                ORDER BY date DESC
                LIMIT ?
            """
            df = pd.read_sql_query(query, conn, params=(symbol, limit))
        if df.empty:
            return df
        df = df.sort_values("date").reset_index(drop=True)
        return df

    def prune_ohlcv(self, symbol: str, max_rows: int = 365) -> int:
        """Keep only the newest ``max_rows`` candles for one symbol."""
        if max_rows < 1:
            raise ValueError("max_rows must be at least 1")

        with self.get_connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM daily_ohlcv
                WHERE symbol = ?
                  AND date NOT IN (
                      SELECT date
                      FROM daily_ohlcv
                      WHERE symbol = ?
                      ORDER BY date DESC
                      LIMIT ?
                  )
                """,
                (symbol, symbol, max_rows),
            )
            conn.commit()
            return cursor.rowcount

    def get_ohlcv_corporate_actions(self, symbol: str) -> list[dict]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ohlcv_corporate_actions WHERE symbol = ? ORDER BY ex_date",
                (symbol,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_ohlcv_corporate_action(
        self, symbol: str, ex_date: str, purpose: str, price_factor: float
    ) -> bool:
        with self.get_connection() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO ohlcv_corporate_actions
                (symbol, ex_date, purpose, price_factor, applied_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    symbol,
                    ex_date,
                    purpose,
                    price_factor,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
            return cursor.rowcount == 1

    def log_signal(self, signal: dict) -> None:
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO signals_log
                (date, symbol, signal_type, close_price, ema20, ema50, ema200, stop_loss, reason, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW')
                """,
                (
                    signal["date"],
                    signal["symbol"],
                    signal["signal_type"],
                    signal["close_price"],
                    signal.get("ema20"),
                    signal.get("ema50"),
                    signal.get("ema200"),
                    signal.get("stop_loss"),
                    signal.get("reason", ""),
                ),
            )
            conn.commit()

    def open_position(
        self,
        symbol: str,
        entry_date: str,
        entry_price: float,
        stop_loss: float,
        portfolio_id: str = "NIFTY_500_WORLD",
    ) -> None:
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO positions (symbol, entry_date, entry_price, stop_loss, portfolio_id, state)
                VALUES (?, ?, ?, ?, ?, 'OPEN')
                """,
                (symbol, entry_date, entry_price, stop_loss, portfolio_id),
            )
            conn.commit()

    def close_position(
        self,
        trade_id: int,
        exit_date: str,
        exit_price: float,
        portfolio_id: str = "NIFTY_500_WORLD",
    ) -> None:
        with self.get_connection() as conn:
            conn.execute(
                """
                UPDATE positions
                SET exit_date = ?, exit_price = ?, state = 'CLOSED'
                WHERE trade_id = ? AND portfolio_id = ?
                """,
                (exit_date, exit_price, trade_id, portfolio_id),
            )
            conn.commit()
