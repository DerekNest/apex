"""Batch (DataFrame-oriented) entry/exit/stop signal generation — ported
from StatisticalArbitrageEngine/signal_generator.py's `generate_signals`,
`extract_trades`, and `signal_stats`.

This is the same rule set signal_service/strategies/statarb.py ports
incrementally for live per-tick evaluation (`_decide`) — deliberately
ported a second time here in its original batch/vectorized shape, not
factored into one shared implementation, because the two serve genuinely
different purposes: this version runs against a full historical DataFrame
for walk-forward validation (validation/statarb_fold_backtest.py), the
live version runs against one event at a time with persistent state across
calls. Forcing them through one code path would mean either the live
strategy holding a growing DataFrame it recomputes from scratch on every
tick (wasteful, and a departure from the incremental design in Phase 2),
or the batch validator driving a live Strategy instance through synthetic
per-tick events (a much less direct port of the original's own batch
function). Both copies implement the identical rule ordering
(breakdown-force-close → stop-loss → time-stop → normal-exit → entry) —
see `_decide` in statarb.py for the incremental version's explicit
docstring cross-reference back to this one.
"""

from __future__ import annotations

import warnings
from typing import Optional

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

DEFAULT_ENTRY_Z = 2.2
DEFAULT_EXIT_Z = 0.5
DEFAULT_STOP_Z = 3.2
TIME_STOP_BARS = 45


def generate_signals(
    spread_df: pd.DataFrame,
    entry_z: float = DEFAULT_ENTRY_Z,
    exit_z: float = DEFAULT_EXIT_Z,
    stop_z: float = DEFAULT_STOP_Z,
    regimes: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """Generate entry/exit signals from the z-score series. Ported
    verbatim from signal_generator.py's `generate_signals` (parameter
    names adjusted from a `cfg: SignalConfig` object to explicit
    entry_z/exit_z/stop_z, and `regime_series` renamed `regimes` — no
    behavior change).

    Returns spread_df augmented with: signal, position, trade_open,
    trade_close, bars_held.
    """
    df = spread_df.copy()
    z = df["zscore_smoothed"].fillna(0)

    n = len(df)
    position = np.zeros(n, dtype=int)
    trade_open = np.zeros(n, dtype=bool)
    trade_close = np.zeros(n, dtype=bool)
    bars_held = np.zeros(n, dtype=int)

    # Minimum holding period: half the half-life (don't close before the
    # spread has had a chance to revert even partially). Guard: NaN/0 when
    # fewer than 60 valid zscore bars exist (e.g. short test windows).
    _raw_min_hold = spread_df["zscore"].rolling(60).std().mean()
    min_hold = 3 if (pd.isna(_raw_min_hold) or _raw_min_hold == 0) else max(3, int(_raw_min_hold * 2))

    current_pos = 0
    hold_count = 0

    for i in range(1, n):
        z_prev = z.iloc[i - 1]  # previous day's z — no look-ahead
        regime = regimes.iloc[i] if regimes is not None else "normal"

        if regime == "breakdown":
            if current_pos != 0:
                position[i] = 0
                trade_close[i] = True
                current_pos = 0
                hold_count = 0
            continue

        if current_pos == 0:
            if z_prev <= -entry_z:
                current_pos = 1
                trade_open[i] = True
                hold_count = 1
            elif z_prev >= entry_z:
                current_pos = -1
                trade_open[i] = True
                hold_count = 1
        else:
            hold_count += 1

            if abs(z_prev) >= stop_z:
                position[i] = 0
                trade_close[i] = True
                current_pos = 0
                hold_count = 0
                continue

            if hold_count > TIME_STOP_BARS:
                position[i] = 0
                trade_close[i] = True
                current_pos = 0
                hold_count = 0
                continue

            if hold_count >= min_hold and abs(z_prev) <= exit_z:
                position[i] = 0
                trade_close[i] = True
                current_pos = 0
                hold_count = 0
                continue

        position[i] = current_pos
        bars_held[i] = hold_count

    df["position"] = position
    df["trade_open"] = trade_open
    df["trade_close"] = trade_close
    df["bars_held"] = bars_held
    df["signal"] = df["position"].shift(1).fillna(0).astype(int)

    return df


def extract_trades(
    signal_df: pd.DataFrame,
    pair_name: str,
    price_y: pd.Series,
    price_x: pd.Series,
) -> pd.DataFrame:
    """Extract individual round-trip trade records from the signal
    series. Ported verbatim."""
    df = signal_df.copy()
    df["price_y"] = price_y
    df["price_x"] = price_x

    trades = []
    in_trade = False
    entry_date = entry_z = entry_spread = entry_pos = None

    for date, row in df.iterrows():
        if not in_trade and row["trade_open"]:
            in_trade = True
            entry_date = date
            entry_z = row["zscore_smoothed"]
            entry_spread = row["spread"]
            entry_pos = row["position"]

        elif in_trade and row["trade_close"]:
            exit_date = date
            exit_z = row["zscore_smoothed"]
            exit_spread = row["spread"]

            spread_pnl = entry_pos * (exit_spread - entry_spread)
            duration = (exit_date - entry_date).days

            trades.append(
                {
                    "pair": pair_name,
                    "direction": "LONG" if entry_pos > 0 else "SHORT",
                    "entry_date": entry_date.date() if hasattr(entry_date, "date") else entry_date,
                    "exit_date": exit_date.date() if hasattr(exit_date, "date") else exit_date,
                    "entry_z": round(entry_z, 3),
                    "exit_z": round(exit_z, 3),
                    "spread_pnl": round(spread_pnl, 5),
                    "duration_d": duration,
                    "stop_hit": abs(exit_z) >= DEFAULT_STOP_Z,
                }
            )

            in_trade = False

    trades_df = pd.DataFrame(trades)
    if not trades_df.empty:
        trades_df["win"] = trades_df["spread_pnl"] > 0
    return trades_df


def signal_stats(signal_df: pd.DataFrame, trades_df: pd.DataFrame, pair_name: str) -> dict:
    """Summary statistics for the signal — ported verbatim."""
    if trades_df.empty:
        return {
            "pair": pair_name,
            "n_trades": 0,
            "win_rate": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "profit_factor": 0.0,
            "avg_duration_d": 0.0,
            "n_stops_hit": 0,
            "pct_in_market": 0.0,
        }

    win_rate = trades_df["win"].mean()
    avg_win = trades_df.loc[trades_df["win"], "spread_pnl"].mean()
    avg_loss = trades_df.loc[~trades_df["win"], "spread_pnl"].mean()
    profit_factor = abs(avg_win / avg_loss) if avg_loss != 0 else float("inf")

    days_in_market = (signal_df["position"] != 0).sum()
    pct_in_market = days_in_market / len(signal_df)

    return {
        "pair": pair_name,
        "n_trades": len(trades_df),
        "win_rate": round(win_rate * 100, 1),
        "avg_win": round(avg_win, 5) if not pd.isna(avg_win) else 0.0,
        "avg_loss": round(avg_loss, 5) if not pd.isna(avg_loss) else 0.0,
        "profit_factor": round(profit_factor, 2),
        "avg_duration_d": round(trades_df["duration_d"].mean(), 1),
        "n_stops_hit": int(trades_df["stop_hit"].sum()),
        "pct_in_market": round(pct_in_market * 100, 1),
    }
