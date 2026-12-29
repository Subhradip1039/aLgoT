"""Pure technical indicator and Hybrid 9-21-50 swing signal evaluation rules."""

from __future__ import annotations

import pandas as pd


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute Hybrid 9-21-50 swing indicators for a single symbol.

    Expects a DataFrame sorted ascending by ``date`` with columns:
    ``['date', 'open', 'high', 'low', 'close', 'volume']``.
    """
    df = df.sort_values("date").copy()

    # Exponential Moving Averages (Hybrid 9-21-50 Swing Stack)
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema21"] = df["close"].ewm(span=21, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    # 50 EMA 10-day slope & 60-day (~3-month) rolling high
    df["ema50_prev10"] = df["ema50"].shift(10)
    df["high_60d"] = df["high"].rolling(window=60, min_periods=60).max()

    # 20-day average volume
    df["vol_sma20"] = df["volume"].rolling(window=20, min_periods=20).mean()

    # Recent 3-day pullback check (Low touched or dipped below 9 EMA in prior 3 bars)
    df["touched_ema9"] = df["low"] <= df["ema9"]
    df["recent_pullback"] = (
        df["touched_ema9"].rolling(window=3, min_periods=1).max().astype(bool)
    )

    return df


def evaluate_entry_signal(df: pd.DataFrame) -> dict | None:
    """Evaluate the latest EOD bar against Hybrid 9-21-50 swing entry rules."""
    if len(df) < 80:
        return None

    df = compute_indicators(df)
    latest = df.iloc[-1]

    required_cols = ["ema9", "ema21", "ema50", "ema50_prev10", "high_60d", "vol_sma20"]
    if any(pd.isna(latest[col]) for col in required_cols):
        return None

    # 1. Medium-Term Trend Guard (Close above flat/rising 50 EMA)
    trend_guard = (latest["close"] > latest["ema50"]) and (
        latest["ema50"] >= latest["ema50_prev10"]
    )

    # 2. Short-Term Swing Momentum Alignment (9 > 21 > 50 EMA)
    momentum_aligned = (latest["ema9"] > latest["ema21"]) and (
        latest["ema21"] > latest["ema50"]
    )

    # 3. Swing Proximity Guard (not overextended above 9 EMA; near 60-day high)
    not_overextended = latest["close"] <= (1.03 * latest["ema9"])
    near_swing_high = latest["close"] >= (0.85 * latest["high_60d"])
    in_setup_zone = not_overextended and near_swing_high

    # 4. 3-Day Pullback to 9 EMA & Bullish Reclaim Trigger
    pullback_reclaim = (
        bool(latest["recent_pullback"])
        and (latest["close"] > latest["ema9"])
        and (latest["close"] > latest["open"])
    )

    # 5. Institutional Volume Confirmation
    volume_confirmed = latest["volume"] >= (1.5 * latest["vol_sma20"])

    if all([trend_guard, momentum_aligned, in_setup_zone, pullback_reclaim, volume_confirmed]):
        # Tightened Swing Risk: Max 5.0% hard stop or 1.5% below 21 EMA
        stop_loss = round(max(latest["close"] * 0.95, latest["ema21"] * 0.985), 2)
        risk_pct = round(((latest["close"] - stop_loss) / latest["close"]) * 100, 2)

        return {
            "date": str(latest["date"]),
            "signal_type": "ENTRY",
            "close_price": round(float(latest["close"]), 2),
            "ema9": round(float(latest["ema9"]), 2),
            "ema21": round(float(latest["ema21"]), 2),
            "ema50": round(float(latest["ema50"]), 2),
            "high_60d": round(float(latest["high_60d"]), 2),
            "stop_loss": stop_loss,
            "risk_pct": risk_pct,
            "reason": "All Hybrid 9-21-50 swing entry conditions passed",
        }

    return None


def evaluate_exit_signal(df: pd.DataFrame, stop_loss_price: float) -> dict | None:
    """Evaluate an open swing position for stop-loss or 9/21 EMA breakdown exits."""
    if len(df) < 60:
        return None

    df = compute_indicators(df)
    latest = df.iloc[-1]
    prev = df.iloc[-2]

    required_cols = ["ema9", "ema21", "vol_sma20"]
    if any(pd.isna(latest[col]) for col in required_cols) or pd.isna(prev["ema9"]):
        return None

    # Condition A: Hard Stop-Loss Breach
    if latest["close"] <= stop_loss_price:
        return {
            "date": str(latest["date"]),
            "signal_type": "EXIT_STOP_LOSS",
            "close_price": round(float(latest["close"]), 2),
            "reason": f"Close ({latest['close']:.2f}) breached Stop-Loss ({stop_loss_price:.2f})",
        }

    # Condition B: 2 Consecutive Closes Below 9 EMA (Short-Term Momentum Stall)
    if (latest["close"] < latest["ema9"]) and (prev["close"] < prev["ema9"]):
        return {
            "date": str(latest["date"]),
            "signal_type": "EXIT_TRAILING_9EMA",
            "close_price": round(float(latest["close"]), 2),
            "reason": "Two consecutive daily closes below 9 EMA",
        }

    # Condition C: High-Volume Break Below 21 EMA
    if (latest["close"] < latest["ema21"]) and (latest["volume"] >= 1.5 * latest["vol_sma20"]):
        return {
            "date": str(latest["date"]),
            "signal_type": "EXIT_21EMA_BREAK",
            "close_price": round(float(latest["close"]), 2),
            "reason": "High-volume breakdown below 21 EMA",
        }

    return None
