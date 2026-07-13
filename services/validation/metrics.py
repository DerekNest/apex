"""Sharpe/Brier scoring — the ground-truth metrics `ValidationResult.value`
holds (ARCHITECTURE.md §2.4: "ValidationResult.value is the harness's
independently computed, ground-truth score against realized outcomes,"
kept in a different object than `Signal.confidence` specifically so they
can't be conflated). Used by the StatArb fold backtester (Sharpe, from
real P&L) and by the decay monitor for any probability-forecasting
strategy (Brier, from realized outcomes vs. predicted probabilities) —
CrossMarket and RegimeGatedTCN.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252


ZERO_VARIANCE_EPSILON = 1e-12


def annualized_sharpe(daily_returns: pd.Series, risk_free_rate: float = 0.0) -> float:
    """Standard annualized Sharpe ratio from a daily return series.
    Returns 0.0 for an empty or effectively-zero-variance series rather
    than NaN/inf — a strategy with no realized variance has generated no
    evidence of edge either way, which a validation gate should treat as
    "not passing positive," not as an error.

    Uses an epsilon threshold rather than `std() == 0`: floating-point
    series that are constant "in spirit" (e.g. `[0.001] * 10`) rarely have
    an exactly-zero std due to representation error, and dividing by that
    near-zero-but-nonzero value produces a spuriously enormous Sharpe
    instead of the intended 0.0 — caught by this module's own test suite.
    """
    if daily_returns.empty or daily_returns.std() < ZERO_VARIANCE_EPSILON:
        return 0.0
    excess = daily_returns - risk_free_rate / TRADING_DAYS_PER_YEAR
    return float(np.sqrt(TRADING_DAYS_PER_YEAR) * excess.mean() / excess.std())


def brier_score(predicted_probabilities: list[float] | np.ndarray, realized_outcomes: list[float] | np.ndarray) -> float:
    """Mean squared error between predicted probability and realized
    binary outcome (0/1) — standard Brier score, lower is better. This is
    what projectChronos's README's `val_brier=0.113` figure is (confirmed
    genuine against the real checkpoint — see common/tcn_model.py's
    docstring)."""
    p = np.asarray(predicted_probabilities, dtype=np.float64)
    y = np.asarray(realized_outcomes, dtype=np.float64)
    if len(p) == 0:
        return float("nan")
    if len(p) != len(y):
        raise ValueError(f"predicted_probabilities and realized_outcomes must be the same length: {len(p)} != {len(y)}")
    return float(np.mean((p - y) ** 2))
