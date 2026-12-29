# Quantitative Techno-Fundamental Swing Blueprint (`logic_trade-v3.md`)
**Upgrade Focus:** Hybrid 9-21-50 EMA Swing Stack (~20–30 Day Holding Horizon, Liquid Nifty 200 Universe)

---

## 1. System Architecture Overview

This blueprint combines **Stage 1 Universe Selection** (Nifty 200 constituents synced from Screener.in into SQLite via `src/update_test_symbols.py`) with **Stage 2 Hybrid 9-21-50 Swing Execution** (executed daily post-market via `run_daily.py`, INDmoney API, and SQLite).

* **Universe (`test_symbols_niftyFLAT` by default):** Uses the user-selected set of `ACTV` BSE security codes. The table may contain 100, 200, 300, or another desired number of companies; index-level regime gating is omitted in favor of stock-level 50-EMA trend structure.
* **Stage 2 (Hybrid 9-21-50 Swing Stack):** Uses the **50-day EMA** as a medium-term trend guard while using the **9-day / 21-day EMA** alignment and 3-day pullback reclaim to capture ~20–30 day swing continuations.

---

## 2. Stage 1: Quantitative Fundamental Universe Filter (Optional Quarterly Screen)

### Stage 1A: Non-Financial Companies (Screener.in Query)
```text
Market Capitalization > 1000 AND
Return on capital employed > 20 AND
Average return on capital employed 3Years > 18 AND
Return on equity > 18 AND
Debt to equity < 0.5 AND
Interest Coverage Ratio > 4 AND
Pledged percentage < 5 AND
Promoter holding > 40 AND
PEG Ratio > 0 AND
PEG Ratio < 1.2 AND
YOY Quarterly profit growth > 10 AND
Operating cash flow 3years > 0 AND
Cash from operations last year / EBITDA last year > 0.7
```

### Stage 1B: Financial Sector (Banks & NBFCs Query)
```text
Market Capitalization > 2500 AND
Return on equity > 15 AND
Return on assets > 1.5 AND
Price to book value < 4 AND
Gross NPA < 2.5 AND
Net NPA < 1.0 AND
Pledged percentage < 5 AND
YOY Quarterly profit growth > 12
```

---

## 3. Stage 2: Hybrid 9-21-50 Swing Entry & Exit Rules

### Why Hybrid 9-21-50 Fits a 20–30 Day Swing Horizon
* **Faster Swing Capture:** Shifting from `20-50-200` to `9-21-50` reduces indicator lag and warms up cleanly within **80 trading days** (well inside the 365-row SQLite retention window).
* **Stock-Level Trend Filter:** Requiring `Close > 50 EMA` with a flat or rising 10-day slope keeps trades aligned with medium-term institutional accumulation without needing a separate Nifty 50 index gate.

### Entry Conditions (All 5 Must Be True on Daily EOD Close)
1. **Medium-Term Trend Guard (`trendGuard`):**
   * `Close > 50 EMA`
   * `50 EMA[today] >= 50 EMA[10 trading days ago]` (flat or rising medium-term trend)
2. **Short-Term Swing Momentum Alignment (`momentumAligned`):**
   * `9 EMA > 21 EMA` AND `21 EMA > 50 EMA`
3. **Swing Proximity Guard (`inSetupZone`):**
   * `Close <= 1.03 * 9 EMA` (within **3.0%** above the 9 EMA so overextended spikes are skipped), AND
   * `Close >= 0.85 * 60-day High` (trading within **15%** of its 3-month swing high).
4. **Pullback & Bullish Reclaim Trigger (`pullbackReclaim`):**
   * Within the last **3 trading days**, `Low <= 9 EMA`, AND
   * Today's `Close > 9 EMA` and `Close > Open` (bullish reclaim candle).
5. **Institutional Volume Confirmation (`volumeConfirmed`):**
   * `Volume >= 1.5 * 20-day Simple Moving Average of Volume`.

### Risk Management & Exit Rules (Tuned for 20–30 Day Swings)
* **Initial Hard Stop-Loss (`stopLossPrice`):**
  * `MAX(Entry_Price * 0.95, 21_EMA * 0.985)`
  * Caps maximum initial loss at **5.0%** or **1.5% below the 21-day EMA**, whichever is tighter.
* **Trailing Swing Profit Exit (`trailingExit`):**
  * Exit on the next market open if `Close < 9 EMA` for **2 consecutive trading days** (locks in 20–30 day swing gains once short-term momentum stalls).
* **Structural Invalidation Exit (`hardExit`):**
  * Immediate exit if `Close <= stopLossPrice` OR `Close < 21 EMA` on high volume (`>= 1.5x` 20-day avg).

---

## 4. Production Python Module (`src/signal_engine.py`)

```python
"""Pure technical indicator and Hybrid 9-21-50 swing signal evaluation rules."""

from __future__ import annotations

import pandas as pd


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("date").copy()

    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema21"] = df["close"].ewm(span=21, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    df["ema50_prev10"] = df["ema50"].shift(10)
    df["high_60d"] = df["high"].rolling(window=60, min_periods=60).max()
    df["vol_sma20"] = df["volume"].rolling(window=20, min_periods=20).mean()

    df["touched_ema9"] = df["low"] <= df["ema9"]
    df["recent_pullback"] = (
        df["touched_ema9"].rolling(window=3, min_periods=1).max().astype(bool)
    )

    return df
```

---

## 5. Operational Checklist (`py3_env` + INDmoney + SQLite)

1. **Universe Sync:** Refresh `test_symbols_niftyFLAT` via `python src/update_test_symbols.py` so only `ACTV` BSE constituents enter `universe`.
2. **OHLCV Delta & Retention:** `run_daily.py` fetches up to **400 trading days** for new symbols or incremental delta candles (`last_date - 5 days` to today) for existing symbols, retaining the newest **365 rows** per symbol in `daily_ohlcv`.
3. **Corporate Action Guard:** Flag any single-day close move `> 20%` in `run_daily.py` to review stock splits or bonus issues before acting on signals.
4. **Zero-Execution Review:** Inspect `NEW` signals in Jupyter (or the planned web UI) and place GTT limit orders manually on the next morning's open.
