"""Zero-execution virtual portfolio and Indian equity delivery cost engine."""

from __future__ import annotations

from datetime import datetime
import pandas as pd

from signal_engine import evaluate_exit_signal


INITIAL_CAPITAL = 500_000.00
PORTFOLIO_IDS = ("NIFTY_500_WORLD", "NIFTY_200_WORLD")


def calculate_delivery_charges(
    price: float,
    qty: int,
    side: str,
    exchange: str = "BSE",
) -> dict[str, float]:
    """Calculate the delivery charges specified by the paper-trading design."""
    side_upper = side.upper()
    if side_upper not in {"BUY", "SELL"}:
        raise ValueError("side must be 'BUY' or 'SELL'")
    if price <= 0 or qty <= 0:
        raise ValueError("price and qty must be positive")

    turnover = round(float(price) * int(qty), 2)
    brokerage = round(min(20.0, max(2.0, turnover * 0.001)), 2)
    stt = float(round(turnover * 0.001))
    exchange_rate = 0.0000375 if exchange.upper() == "BSE" else 0.0000297
    exchange_txn = round(turnover * exchange_rate, 2)
    sebi_charges = round(turnover * 0.000001, 2)
    stamp_duty = float(round(turnover * 0.00015)) if side_upper == "BUY" else 0.0
    dp_charges = round(18.50 * 1.18, 2) if side_upper == "SELL" else 0.0
    gst = round((brokerage + exchange_txn + sebi_charges) * 0.18, 2)
    total_charges = round(
        brokerage + stt + exchange_txn + sebi_charges + stamp_duty + dp_charges + gst,
        2,
    )
    net_amount = round(
        turnover + total_charges if side_upper == "BUY" else turnover - total_charges,
        2,
    )
    return {
        "turnover": turnover,
        "brokerage": brokerage,
        "stt": stt,
        "exchange_txn": exchange_txn,
        "sebi_charges": sebi_charges,
        "stamp_duty": stamp_duty,
        "dp_charges": dp_charges,
        "gst": gst,
        "total_charges": total_charges,
        "net_amount": net_amount,
    }


def compute_xirr(cashflows: list[tuple[str, float]], guess: float = 0.15) -> float | None:
    """Return annualized XIRR as a percentage, or ``None`` if unsolvable."""
    if len(cashflows) < 2:
        return None
    try:
        dates = [datetime.strptime(date, "%Y-%m-%d") for date, _ in cashflows]
    except ValueError:
        return None
    amounts = [float(amount) for _, amount in cashflows]
    if not (any(amount < 0 for amount in amounts) and any(amount > 0 for amount in amounts)):
        return None
    start = dates[0]
    periods = [(date - start).days / 365.0 for date in dates]
    if max(periods) == 0:
        return 0.0

    rate = guess
    for _ in range(100):
        if rate <= -0.999:
            rate = -0.99
        try:
            npv = sum(amount / ((1 + rate) ** period) for amount, period in zip(amounts, periods))
            derivative = sum(
                -period * amount / ((1 + rate) ** (period + 1))
                for amount, period in zip(amounts, periods)
            )
        except (OverflowError, ZeroDivisionError):
            return None
        if abs(npv) < 1e-6:
            return round(rate * 100, 2)
        if derivative == 0:
            return None
        rate -= npv / derivative
    return None


class PaperPortfolioManager:
    """Manage virtual wallet state using atomic SQLite transactions."""

    def __init__(self, db, portfolio_id: str = "NIFTY_500_WORLD"):
        if portfolio_id not in PORTFOLIO_IDS:
            raise ValueError(f"Unknown paper portfolio: {portfolio_id}")
        self.db = db
        self.portfolio_id = portfolio_id

    @staticmethod
    def _today() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def buy(
        self,
        signal_id: int | None,
        symbol: str,
        company_name: str | None,
        qty: int,
        entry_date: str,
        entry_price: float,
        stop_loss: float,
    ) -> dict:
        qty = int(qty)
        if qty <= 0:
            raise ValueError("Quantity must be greater than zero")
        charges = calculate_delivery_charges(entry_price, qty, "BUY")
        with self.db.get_connection() as conn:
            wallet = conn.execute(
                "SELECT * FROM paper_portfolios WHERE portfolio_id = ?",
                (self.portfolio_id,),
            ).fetchone()
            if wallet is None:
                raise ValueError("Paper portfolio is not initialized")
            eligible = conn.execute(
                """
                SELECT 1 FROM paper_portfolio_symbols
                WHERE portfolio_id = ? AND symbol = ?
                LIMIT 1
                """,
                (self.portfolio_id, symbol),
            ).fetchone()
            if eligible is None:
                raise ValueError(f"{symbol} is not part of {self.portfolio_id}")
            duplicate = conn.execute(
                """
                SELECT 1 FROM paper_trades
                WHERE portfolio_id = ? AND symbol = ? AND status = 'OPEN'
                LIMIT 1
                """,
                (self.portfolio_id, symbol),
            ).fetchone()
            if duplicate:
                raise ValueError(f"An open paper position already exists for {symbol}")
            if float(wallet["available_cash"]) < charges["net_amount"]:
                raise ValueError("Insufficient paper wallet cash")
            now = self._today()
            cursor = conn.execute(
                """
                INSERT INTO paper_trades
                (signal_id, symbol, company_name, qty, entry_date, entry_price, stop_loss,
                 buy_turnover, buy_charges, net_buy_cost, portfolio_id, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                """,
                (
                    signal_id, symbol, company_name, qty, entry_date, entry_price,
                    stop_loss, charges["turnover"], charges["total_charges"],
                    charges["net_amount"], self.portfolio_id,
                ),
            )
            trade_id = cursor.lastrowid
            balance = round(float(wallet["available_cash"]) - charges["net_amount"], 2)
            conn.execute(
                "UPDATE paper_portfolios SET available_cash = ?, updated_at = ? WHERE portfolio_id = ?",
                (balance, now, self.portfolio_id),
            )
            conn.execute(
                """
                INSERT INTO paper_ledger
                (txn_date, txn_type, trade_id, symbol, portfolio_id, amount, balance_after, notes)
                VALUES (?, 'BUY_DEBIT', ?, ?, ?, ?, ?, ?)
                """,
                (entry_date, trade_id, symbol, self.portfolio_id, -charges["net_amount"], balance, "Paper CNC buy"),
            )
            if signal_id is not None:
                conn.execute(
                    """
                    INSERT INTO paper_signal_status (portfolio_id, signal_id, status, updated_at)
                    VALUES (?, ?, 'REVIEWED', ?)
                    ON CONFLICT(portfolio_id, signal_id) DO UPDATE SET
                        status = excluded.status,
                        updated_at = excluded.updated_at
                    """,
                    (self.portfolio_id, signal_id, now),
                )
        return {"trade_id": trade_id, "charges": charges, "balance_after": balance}

    def sell(self, trade_id: int, exit_date: str, exit_price: float, exit_reason: str) -> dict:
        with self.db.get_connection() as conn:
            trade = conn.execute(
                """
                SELECT * FROM paper_trades
                WHERE trade_id = ? AND portfolio_id = ? AND status = 'OPEN'
                """,
                (trade_id, self.portfolio_id),
            ).fetchone()
            if trade is None:
                raise ValueError("Open paper trade not found")
            charges = calculate_delivery_charges(exit_price, trade["qty"], "SELL")
            proceeds = charges["net_amount"]
            pnl = round(proceeds - float(trade["net_buy_cost"]), 2)
            return_pct = round(pnl / float(trade["net_buy_cost"]) * 100, 2)
            wallet = conn.execute(
                "SELECT available_cash FROM paper_portfolios WHERE portfolio_id = ?",
                (self.portfolio_id,),
            ).fetchone()
            balance = round(float(wallet["available_cash"]) + proceeds, 2)
            conn.execute(
                """
                UPDATE paper_trades
                SET exit_date = ?, exit_price = ?, exit_reason = ?, sell_turnover = ?,
                    sell_charges = ?, net_sell_proceeds = ?, realized_pnl = ?,
                    return_pct = ?, status = 'CLOSED'
                WHERE trade_id = ?
                """,
                (
                    exit_date, exit_price, exit_reason, charges["turnover"],
                    charges["total_charges"], proceeds, pnl, return_pct, trade_id,
                ),
            )
            conn.execute(
                "UPDATE paper_portfolios SET available_cash = ?, updated_at = ? WHERE portfolio_id = ?",
                (balance, self._today(), self.portfolio_id),
            )
            conn.execute(
                """
                INSERT INTO paper_ledger
                (txn_date, txn_type, trade_id, symbol, portfolio_id, amount, balance_after, notes)
                VALUES (?, 'SELL_CREDIT', ?, ?, ?, ?, ?, ?)
                """,
                (exit_date, trade_id, trade["symbol"], self.portfolio_id, proceeds, balance, exit_reason),
            )
        return {"trade_id": trade_id, "symbol": trade["symbol"], "pnl": pnl, "charges": charges}

    def process_automated_exits(
        self,
        history: dict[str, pd.DataFrame],
        portfolio_id: str | None = None,
    ) -> list[dict]:
        """Close open paper trades when the strategy emits an exit signal."""
        if portfolio_id is not None and portfolio_id not in PORTFOLIO_IDS:
            raise ValueError(f"Unknown paper portfolio: {portfolio_id}")
        closed: list[dict] = []
        with self.db.get_connection() as conn:
            query = "SELECT * FROM paper_trades WHERE status = 'OPEN'"
            params: tuple[str, ...] = ()
            if portfolio_id is not None:
                query += " AND portfolio_id = ?"
                params = (portfolio_id,)
            trades = [dict(row) for row in conn.execute(query, params).fetchall()]
        for trade in trades:
            frame = history.get(trade["symbol"], pd.DataFrame())
            signal = evaluate_exit_signal(frame, float(trade["stop_loss"])) if not frame.empty else None
            if signal is None:
                continue
            result = PaperPortfolioManager(self.db, trade["portfolio_id"]).sell(
                trade["trade_id"], signal["date"], signal["close_price"], signal["signal_type"]
            )
            with self.db.get_connection() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO signals_log
                    (date, symbol, signal_type, close_price, stop_loss, reason, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'NEW')
                    """,
                    (
                        signal["date"], trade["symbol"], signal["signal_type"],
                        signal["close_price"], trade["stop_loss"], signal["reason"],
                    ),
                )
            closed.append(result | {"portfolio_id": trade["portfolio_id"], "reason": signal["reason"]})
        return closed

    def reset(self) -> None:
        """Reset this virtual portfolio and remove its paper-trading history."""
        now = self._today()
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM paper_trades WHERE portfolio_id = ?", (self.portfolio_id,))
            conn.execute("DELETE FROM paper_ledger WHERE portfolio_id = ?", (self.portfolio_id,))
            conn.execute(
                """
                UPDATE paper_portfolios
                SET initial_capital = ?, available_cash = ?, updated_at = ?
                WHERE portfolio_id = ?
                """,
                (INITIAL_CAPITAL, INITIAL_CAPITAL, now, self.portfolio_id),
            )
            conn.execute(
                """
                INSERT INTO paper_ledger
                (txn_date, txn_type, portfolio_id, amount, balance_after, notes)
                VALUES (?, 'RESET', ?, ?, ?, 'Paper portfolio reset')
                """,
                (now, self.portfolio_id, -INITIAL_CAPITAL, INITIAL_CAPITAL),
            )

    def summary(self) -> dict:
        with self.db.get_connection() as conn:
            wallet = dict(conn.execute(
                "SELECT * FROM paper_portfolios WHERE portfolio_id = ?",
                (self.portfolio_id,),
            ).fetchone())
            open_trades = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT p.*, COALESCE(p.company_name, u.company_name) AS display_company_name
                    FROM paper_trades p
                    LEFT JOIN universe u ON u.symbol = p.symbol
                    WHERE p.portfolio_id = ? AND p.status = 'OPEN'
                    """
                , (self.portfolio_id,)).fetchall()
            ]
            closed = conn.execute(
                """
                SELECT p.*, COALESCE(p.company_name, u.company_name) AS display_company_name
                FROM paper_trades p
                LEFT JOIN universe u ON u.symbol = p.symbol
                WHERE p.portfolio_id = ? AND p.status = 'CLOSED'
                ORDER BY p.exit_date DESC, p.trade_id DESC
                """
            , (self.portfolio_id,)).fetchall()
            ledger = [dict(row) for row in conn.execute(
                "SELECT * FROM paper_ledger WHERE portfolio_id = ? ORDER BY ledger_id",
                (self.portfolio_id,),
            ).fetchall()]

        invested = 0.0
        holdings = 0.0
        estimated_sell_charges = 0.0
        open_positions = []
        for trade in open_trades:
            row = self.db.load_ohlcv_df(trade["symbol"], limit=1)
            last_close = float(row.iloc[-1]["close"]) if not row.empty else float(trade["entry_price"])
            market_value = round(last_close * trade["qty"], 2)
            sell_cost = calculate_delivery_charges(last_close, trade["qty"], "SELL")
            invested += float(trade["net_buy_cost"])
            holdings += market_value
            estimated_sell_charges += sell_cost["total_charges"]
            open_positions.append({**trade, "company_name": trade.get("display_company_name") or trade.get("company_name"), "last_close": last_close, "market_value": market_value,
                                   "unrealized_pnl": round(sell_cost["net_amount"] - trade["net_buy_cost"], 2),
                                   "unrealized_pct": round((sell_cost["net_amount"] - trade["net_buy_cost"]) / trade["net_buy_cost"] * 100, 2)})
        realized = round(sum(float(row["realized_pnl"] or 0) for row in closed), 2)
        total_equity = round(float(wallet["available_cash"]) + holdings, 2)
        total_charges = round(sum(float(row["buy_charges"] or 0) + float(row["sell_charges"] or 0) for row in closed) +
                              sum(float(row["buy_charges"] or 0) for row in open_trades), 2)
        unrealized = round(holdings - estimated_sell_charges - invested, 2)
        initial = float(wallet["initial_capital"])
        flows = [(row["txn_date"], float(row["amount"])) for row in ledger if row["txn_type"] in {"DEPOSIT", "RESET"}]
        flows.append((self._today(), total_equity))
        wins = sum(1 for row in closed if float(row["realized_pnl"] or 0) > 0)
        return {
            "initial_capital": initial,
            "available_cash": round(float(wallet["available_cash"]), 2),
            "invested_value": round(invested, 2),
            "current_holdings_value": round(holdings, 2),
            "total_equity": total_equity,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "total_charges_paid": total_charges,
            "net_return_pct": round((total_equity - initial) / initial * 100, 2),
            "win_rate_pct": round(wins / len(closed) * 100, 2) if closed else 0.0,
            "xirr_pct": compute_xirr(flows),
            "open_positions": open_positions,
            "closed_trades": [
                {
                    **dict(row),
                    "company_name": row["display_company_name"] or row["company_name"],
                }
                for row in closed
            ],
        }
