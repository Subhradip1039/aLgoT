# Virtual Paper-Trading & Portfolio Analytics Portal (`paper_trading_design.md`)
**System Extension:** Zero-Execution Virtual Wallet, Automated Signal-Driven Simulation, Indian Equity Delivery Cost Engine & XIRR Analytics

---

## 1. Objective & Scope

Extend the local **Hybrid 9-21-50 Swing Signal System** (`data/trading_signals.db` + FastAPI dashboard) with a **Virtual Paper-Trading Portal** starting with a **₹5,00,000** simulated wallet.

* **Zero Real-Money Execution:** All buy/sell executions occur strictly inside SQLite (`data/trading_signals.db`). No live broker orders are placed.
* **Independent Universe Portfolios:** The shared signal algorithm can be evaluated against the same symbol table while paper performance is tracked separately for `NIFTY_500_WORLD` and `NIFTY_200_WORLD`, each with its own ₹5,00,000 starting wallet.
* **Signal-Driven Workflow:**
  1. **Manual / One-Click Entry from `ENTRY` Signals:** Review `NEW` buy signals on the web portal, enter desired quantity (or use suggested position sizing), and execute a simulated **CNC (Equity Delivery) Buy** from the virtual wallet.
  2. **Automated Daily Price & Exit Tracking:** When `run_daily.py` syncs EOD candles and runs `evaluate_exit_signal()`, any open paper position that triggers an `EXIT_STOP_LOSS`, `EXIT_TRAILING_9EMA`, or `EXIT_21EMA_BREAK` signal is **automatically closed** at that day's EOD close price (or next-open simulated fill), deducting realistic Indian delivery sell charges and crediting net proceeds back to the virtual wallet.
  3. **Portfolio Performance & XIRR:** Continuously tracks realized P&L, unrealized MTM P&L, net return %, win rate, max drawdown, and annualized **XIRR** across all wallet cash flows.

---

## 2. Indian Equity Delivery (CNC) Statutory & Brokerage Charge Schedule

Every simulated **BUY** and **SELL** leg calculates exact transaction costs before debiting or crediting the selected row in `paper_portfolios` so net returns match live Indian retail brokerage conditions.

| Charge Component | Buy Leg (CNC Delivery) | Sell Leg (CNC Delivery) | Calculation Basis & Notes |
| :--- | :--- | :--- | :--- |
| **Brokerage** | `min(₹20, max(₹2, 0.1% * Turnover))` | `min(₹20, max(₹2, 0.1% * Turnover))` | Lower of flat ₹20/order or 0.1% of trade value, subject to ₹2 minimum per order |
| **STT (Securities Transaction Tax)** | `0.10%` of Buy Turnover | `0.10%` of Sell Turnover | Rounded to nearest integer rupee (`round(turnover * 0.001)`) per Indian exchange rules |
| **Exchange Transaction Charges** | `0.00375%` (BSE) / `0.00297%` (NSE) | `0.00375%` (BSE) / `0.00297%` (NSE) | Applied on total turnover (`BSE_500xxx` uses BSE rate by default) |
| **SEBI Turnover Fees** | `0.0001%` (`₹10 / crore`) | `0.0001%` (`₹10 / crore`) | Applied on total turnover |
| **Stamp Duty** | `0.015%` (`₹1,500 / crore`) | `₹0.00` | Charged on **Buy side only** for equity delivery; rounded to nearest rupee |
| **DP (Depository Participant) Charges** | `₹0.00` | `₹18.50 + 18% GST` = **`₹21.83`** | Charged once per ISIN/symbol sold per day on delivery sell |
| **GST** | `18%` on `(Brokerage + Exchange + SEBI)` | `18%` on `(Brokerage + Exchange + SEBI)` | DP charge GST (`₹3.33`) is included in the `₹21.83` DP total |

### Worked Cost Example (Buy ₹50,000 -> Sell ₹55,000 on BSE)

1. **Buy Leg (`Turnover = ₹50,000.00`):**
   * Brokerage: `min(20, max(2, 50.00))` = **`₹20.00`**
   * STT (`0.1%`): `round(50.00)` = **`₹50.00`**
   * Exchange (`0.00375%`): **`₹1.88`**
   * SEBI (`0.0001%`): **`₹0.05`**
   * Stamp Duty (`0.015%`): `round(7.50)` = **`₹8.00`**
   * GST (`18%` on `20.00 + 1.88 + 0.05`): **`₹3.95`**
   * **Total Buy Charges:** **`₹83.88`** -> **Total Wallet Debit:** **`₹50,083.88`**
2. **Sell Leg (`Turnover = ₹55,000.00`):**
   * Brokerage: `min(20, max(2, 55.00))` = **`₹20.00`**
   * STT (`0.1%`): `round(55.00)` = **`₹55.00`**
   * Exchange (`0.00375%`): **`₹2.06`**
   * SEBI (`0.0001%`): **`₹0.06`**
   * DP Charges (`₹18.50 + 18% GST`): **`₹21.83`**
   * GST (`18%` on `20.00 + 2.06 + 0.06`): **`₹3.98`**
   * **Total Sell Charges:** **`₹102.93`** -> **Net Wallet Credit:** **`₹54,897.07`**
3. **Net Realized Profit:** `₹54,897.07 - ₹50,083.88` = **`+₹4,813.19`** (`+9.61%` net after `₹186.81` round-trip charges).

---

## 3. SQLite Database Schema Extensions (`data/trading_signals.db`)

`paper_portfolios` stores one cash balance per portfolio profile, and
`paper_portfolio_symbols` records which active Screener constituents belong to
each profile. `paper_trades`, `paper_ledger`, and legacy manual `positions`
carry `portfolio_id`; existing paper state is assigned to `NIFTY_500_WORLD`
and `NIFTY_200_WORLD` is initialized with fresh ₹5,00,000 capital.
`paper_signal_status` keeps review, ignore, and paper-buy status separate per
portfolio while the generated technical signal remains shared.

`DatabaseManager.init_db()` creates the following portfolio tables while keeping
`signals_log` and `daily_ohlcv` shared. `paper_wallet` remains as a compatibility
table for the original single-wallet implementation; `paper_portfolios` is the
authoritative wallet table used by the application.

```sql
-- Compatibility wallet for the original default portfolio.
CREATE TABLE IF NOT EXISTS paper_wallet (
    wallet_id INTEGER PRIMARY KEY CHECK (wallet_id = 1),
    initial_capital REAL NOT NULL DEFAULT 500000.00,
    available_cash REAL NOT NULL DEFAULT 500000.00,
    updated_at TEXT NOT NULL
);

-- One wallet per independent paper portfolio.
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

-- Paper Portfolio Trades (Open & Closed Positions).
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

-- Immutable portfolio cash-flow ledger (for XIRR and audit trail).
CREATE TABLE IF NOT EXISTS paper_ledger (
    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_date TEXT NOT NULL,
    txn_type TEXT NOT NULL CHECK (txn_type IN ('DEPOSIT', 'BUY_DEBIT', 'SELL_CREDIT', 'RESET')),
    trade_id INTEGER,
    symbol TEXT,
    portfolio_id TEXT NOT NULL DEFAULT 'NIFTY_500_WORLD',
    amount REAL NOT NULL,         -- Negative for outflows/buys, Positive for deposits/sells
    balance_after REAL NOT NULL,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_paper_trades_status ON paper_trades(status, symbol);
CREATE INDEX IF NOT EXISTS idx_paper_trades_portfolio ON paper_trades(portfolio_id, status);
CREATE INDEX IF NOT EXISTS idx_paper_ledger_date ON paper_ledger(txn_date);
```

---

## 4. Python Cost & XIRR Calculation Engine (`src/paper_engine.py`)

### A. Delivery Transaction Cost Calculator

```python
from __future__ import annotations


def calculate_delivery_charges(
    price: float,
    qty: int,
    side: str,
    exchange: str = "BSE",
) -> dict[str, float]:
    """Calculate Indian Equity Delivery (CNC) brokerage, STT, DP, and statutory taxes."""
    side_upper = side.upper()
    if side_upper not in {"BUY", "SELL"}:
        raise ValueError("side must be 'BUY' or 'SELL'")

    turnover = round(price * qty, 2)

    # Brokerage: Lower of flat Rs 20 or 0.1% of turnover, subject to Rs 2 minimum
    raw_brokerage = turnover * 0.001
    brokerage = round(min(20.0, max(2.0, raw_brokerage)), 2)

    # STT: 0.1% on both buy and sell delivery turnover (rounded to nearest rupee)
    stt = float(round(turnover * 0.001))

    # Exchange transaction charges: BSE 0.00375% vs NSE 0.00297%
    exch_rate = 0.0000375 if exchange.upper() == "BSE" else 0.0000297
    exchange_txn = round(turnover * exch_rate, 2)

    # SEBI turnover charges: Rs 10 per crore (0.0001%)
    sebi_charges = round(turnover * 0.000001, 2)

    # Stamp duty: 0.015% on BUY side only (rounded to nearest rupee)
    stamp_duty = float(round(turnover * 0.00015)) if side_upper == "BUY" else 0.0

    # DP Charges: Rs 18.50 + 18% GST = Rs 21.83 once per ISIN sold per day
    dp_charges = round(18.50 * 1.18, 2) if side_upper == "SELL" else 0.0

    # GST: 18% on Brokerage + Exchange + SEBI charges
    gst = round((brokerage + exchange_txn + sebi_charges) * 0.18, 2)

    total_charges = round(
        brokerage + stt + exchange_txn + sebi_charges + stamp_duty + dp_charges + gst,
        2,
    )

    net_amount = (
        round(turnover + total_charges, 2)
        if side_upper == "BUY"
        else round(turnover - total_charges, 2)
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
```

### B. Portfolio XIRR Calculation (Newton-Raphson Solver)

To compute true money-weighted annualized returns (**XIRR**):
1. Treat the initial **₹5,00,000** deposit on `start_date` as a **negative cash flow** (`-500000.0`).
2. Treat any subsequent manual capital top-ups as negative cash flows (`-amount`), or treat internal buy/sell rotations as self-contained within the wallet and use:
   * Cash flow 0: `(wallet_created_date, -initial_capital)`
   * Final terminal cash flow: `(today, current_total_equity)` where `current_total_equity = available_cash + sum(open_qty * latest_close - estimated_sell_charges)`
3. Solve for annualized rate $r$ where:
   $$\sum_{i=0}^{n} rac{CF_i}{(1 + r)^{(d_i - d_0)/365.0}} = 0$$

```python
from datetime import datetime


def compute_xirr(cashflows: list[tuple[str, float]], guess: float = 0.15) -> float | None:
    """Compute annualized XIRR (%) from a list of (YYYY-MM-DD, amount) tuples."""
    if len(cashflows) < 2:
        return None

    dates = [datetime.strptime(d, "%Y-%m-%d") for d, _ in cashflows]
    amounts = [float(a) for _, a in cashflows]

    if not (any(a < 0 for a in amounts) and any(a > 0 for a in amounts)):
        return None

    d0 = dates[0]
    days = [(d - d0).days / 365.0 for d in dates]

    # Guard against same-day division by zero
    if max(days) == 0:
        return 0.0

    rate = guess
    for _ in range(100):
        if rate <= -0.999:
            rate = -0.99
        npv = sum(cf / ((1.0 + rate) ** t) for cf, t in zip(amounts, days))
        d_npv = sum(-t * cf / ((1.0 + rate) ** (t + 1.0)) for cf, t in zip(amounts, days))
        if abs(npv) < 1e-6:
            return round(rate * 100, 2)
        if d_npv == 0:
            break
        rate -= npv / d_npv

    return None
```

---

## 5. End-to-End Automated Trade Lifecycle

### Step 1: Buy Execution (Portal UI -> `POST /paper/buy`)
1. User clicks **Paper Buy** on an `ENTRY` signal in the dashboard (default allocation e.g. `20%` of initial capital = `₹1,00,000` per slot, `qty = int(allocation // entry_price)`).
2. System calculates `buy_charges = calculate_delivery_charges(entry_price, qty, "BUY")`.
3. Validates the selected `paper_portfolios.available_cash >= buy_charges["net_amount"]` and prevents duplicate open positions in the same portfolio and `symbol`.
4. Atomically in SQLite:
   * Deducts `net_amount` from the selected `paper_portfolios.available_cash`.
   * Inserts row into `paper_trades` (`status = 'OPEN'`).
   * Appends `BUY_DEBIT` entry to `paper_ledger`.
   * Marks `signals_log.status = 'REVIEWED'`.

### Step 2: Automated Daily Price Tracking & Auto-Sell (`run_daily.py`)
1. After `sync_history()` updates `daily_ohlcv` with today's closing prices from INDmoney:
2. Query all rows in `paper_trades WHERE status = 'OPEN'`.
3. For each open paper position:
   * Load latest 365 candles from `daily_ohlcv` and run `evaluate_exit_signal(frame, float(trade["stop_loss"]))`.
   * If an exit signal triggers (`EXIT_STOP_LOSS`, `EXIT_TRAILING_9EMA`, or `EXIT_21EMA_BREAK`):
     * Compute `sell_charges = calculate_delivery_charges(latest_close, trade["qty"], "SELL")`.
     * Compute `realized_pnl = sell_charges["net_amount"] - trade["net_buy_cost"]`.
     * Compute `return_pct = (realized_pnl / trade["net_buy_cost"]) * 100`.
     * Update `paper_trades` (`status = 'CLOSED'`, `exit_date`, `exit_price`, `exit_reason`, `realized_pnl`, `return_pct`).
     * Credit `sell_charges["net_amount"]` back to the selected `paper_portfolios.available_cash` and log `SELL_CREDIT` in `paper_ledger`.
     * Record the exit signal in `signals_log` for full auditability.

---

## 6. FastAPI Portal Endpoints & Dashboard KPIs

### Backend Routes (`app.py`)
| Method & Path | Purpose |
| :--- | :--- |
| `GET /` | Main dashboard displaying Wallet KPIs, `NEW` Buy Signals with **Paper Buy** forms, Open Paper Positions (live MTM), and Closed Trade History |
| `POST /paper/buy?portfolio=...` | Validates the selected portfolio balance, computes buy brokerage/STT/stamp duty, opens a `paper_trades` position, and debits `paper_portfolios` |
| `POST /paper/sell/{trade_id}?portfolio=...` | Allows manual early exit for the selected portfolio, deducting sell brokerage/STT/DP charges and crediting its wallet |
| `POST /paper/reset?portfolio=...` | Resets the selected virtual portfolio to `₹5,00,000.00` with confirmation |
| `GET /api/paper/summary?portfolio=...` | Returns JSON metrics for the selected portfolio: `initial_capital`, `available_cash`, `invested_value`, `current_holdings_value`, `total_equity`, `realized_pnl`, `unrealized_pnl`, `total_charges_paid`, `net_return_pct`, `win_rate_pct`, and `xirr_pct` |

### Top-Level Dashboard Metric Cards
1. **Total Portfolio Value:** `Available Cash + Current Market Value of Open Positions` (e.g., `₹5,24,610.50`)
2. **Available Wallet Cash:** Liquid cash ready for new `ENTRY` signals (e.g., `₹2,18,450.00`)
3. **Net Return (%) & Total P&L:** `(Total Portfolio Value - ₹5,00,000) / ₹5,00,000 * 100` (net of all brokerage, STT, stamp duty, GST, and DP fees)
4. **Portfolio XIRR (%):** Annualized money-weighted return computed from `paper_ledger` cash flows + current MTM valuation
5. **Realized vs. Unrealized P&L & Total Fees Paid:** Transparent breakdown of booked profits, open MTM gains/losses, and cumulative statutory/brokerage drag

---

## 7. Implementation Sequence
1. **`src/paper_engine.py`:** Add `calculate_delivery_charges()`, `compute_xirr()`, and `PaperPortfolioManager` (atomic buy, auto-exit evaluation, manual close, and KPI aggregation).
2. **`src/db_manager.py`:** Create the compatibility `paper_wallet` table and the authoritative multi-portfolio tables (`paper_portfolios`, `paper_portfolio_symbols`, `paper_signal_status`, `paper_trades`, and `paper_ledger`) in `init_db()`.
3. **`run_daily.py`:** Hook `PaperPortfolioManager.process_automated_exits()` right after `sync_history()` so open paper positions automatically close on `EXIT` signals.
4. **`app.py` & `templates/dashboard.html`:** Add the Virtual Wallet KPI banner, **Paper Buy** action on `ENTRY` signals (with live fee preview), **Open Paper Positions** table with MTM P&L, and **Closed Trades Ledger**.
