"""Pair-spread math — ported from StatisticalArbitrageEngine/spread_model.py.

This is the authoritative version: arbiter/backend/spread_model.py turned
out to be a near-identical copy of the same module (same functions, same
docstrings), confirming StatisticalArbitrageEngine as the source of truth
rather than something arbiter derived independently. Ported here (not
arbiter's copy) for that reason.

Only what `signal_service`'s strategies actually call at inference time is
ported: `compute_spread` (rolling hedge ratio + z-score) and `detect_regime`.
`fit_ou_process`, `spread_quality_report`, and `plot_spread` are the
original's offline backtest-reporting/visualization helpers — not part of
the live signal path, so not ported (no reason to carry code that has
nothing to call it).
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")


def compute_spread(
    price_y: pd.Series,
    price_x: pd.Series,
    window: int = 40,
    hedge_method: str = "ols",
) -> pd.DataFrame:
    """Compute the spread, rolling hedge ratio, and z-score for a pair.

    Defaults (window=40, hedge_method="ols") match
    StatisticalArbitrageEngine/config.py's `SignalConfig` daily-resolution
    defaults — the ones the walk-forward-validated OOS Sharpe was actually
    produced with, not arbitrary choices.

    Returns a DataFrame with columns: log_y, log_x, hedge_ratio, spread,
    spread_mean, spread_std, zscore, zscore_smoothed.
    """
    log_y = np.log(price_y).rename("log_y")
    log_x = np.log(price_x).rename("log_x")

    df = pd.DataFrame({"log_y": log_y, "log_x": log_x}).dropna()

    if hedge_method == "ols":
        hedges = _rolling_ols_hedge(df["log_y"], df["log_x"], window)
    elif hedge_method == "kalman":
        hedges = _kalman_filter_hedge(df["log_y"], df["log_x"])
    else:
        raise ValueError(f"unknown hedge_method: {hedge_method!r}")

    df["hedge_ratio"] = hedges
    df["spread"] = df["log_y"] - df["hedge_ratio"] * df["log_x"]

    df["spread_mean"] = df["spread"].rolling(window, min_periods=window // 2).mean()
    df["spread_std"] = df["spread"].rolling(window, min_periods=window // 2).std()

    df["zscore"] = (df["spread"] - df["spread_mean"]) / df["spread_std"]
    df["zscore_smoothed"] = df["zscore"].ewm(span=3, adjust=False).mean()

    return df


def fixed_hedge_spread(log_y: pd.Series, log_x: pd.Series, hedge_ratio: float, window: int = 40) -> pd.DataFrame:
    """Spread and rolling z-score for a hedge ratio that is held FIXED
    (fit earlier, on data before this series' decision days) rather than
    re-estimated every bar the way `compute_spread` does.

    This is the construction the walk-forward validation scores
    (validation/statarb_fold_backtest.py: hedge fit on the train window,
    applied unchanged to the test window), and the live StatArbStrategy
    uses the same function so that what trades is what was validated.
    Same columns as `compute_spread`.
    """
    spread = log_y - hedge_ratio * log_x
    spread_mean = spread.rolling(window, min_periods=window // 2).mean()
    spread_std = spread.rolling(window, min_periods=window // 2).std().replace(0, np.nan)
    zscore = (spread - spread_mean) / spread_std
    return pd.DataFrame(
        {
            "log_y": log_y,
            "log_x": log_x,
            "hedge_ratio": hedge_ratio,
            "spread": spread,
            "spread_mean": spread_mean,
            "spread_std": spread_std,
            "zscore": zscore,
            "zscore_smoothed": zscore.ewm(span=3, adjust=False).mean(),
        }
    )


def _rolling_ols_hedge(log_y: pd.Series, log_x: pd.Series, window: int) -> pd.Series:
    """Vectorized rolling OLS hedge ratio (normal equations on each window)."""
    n = len(log_y)
    betas = np.full(n, np.nan)
    y_arr = log_y.values
    x_arr = log_x.values

    for i in range(window - 1, n):
        y_w = y_arr[i - window + 1 : i + 1]
        x_w = x_arr[i - window + 1 : i + 1]

        x_dm = x_w - x_w.mean()
        y_dm = y_w - y_w.mean()
        denom = np.dot(x_dm, x_dm)
        if denom < 1e-10:
            continue
        betas[i] = np.dot(x_dm, y_dm) / denom

    result = pd.Series(betas, index=log_y.index)
    result = result.ffill()
    return result


def _kalman_filter_hedge(
    log_y: pd.Series,
    log_x: pd.Series,
    v_w: float = 1e-5,
    v_v: float = 1e-3,
) -> pd.Series:
    """1D Kalman filter hedge ratio. Not the default (StatisticalArbitrageEngine's
    own config comment: "rolling OLS — more stable than Kalman on value
    stocks") — kept because CFG.signal.hedge_method supports it and a future
    strategy config might choose it per-pair."""
    n = len(log_y)
    betas = np.zeros(n)

    warmup = min(20, n // 4)
    x_warm = log_x.values[:warmup]
    y_warm = log_y.values[:warmup]
    x_dm = x_warm - x_warm.mean()
    y_dm = y_warm - y_warm.mean()
    denom = np.dot(x_dm, x_dm)
    beta = np.dot(x_dm, y_dm) / denom if denom > 1e-10 else 1.0

    P = v_v / v_w

    y_vals = log_y.values
    x_vals = log_x.values

    for i in range(n):
        x_i = x_vals[i]
        y_i = y_vals[i]

        P = P + v_w

        y_pred = beta * x_i
        error = y_i - y_pred
        S = (x_i**2) * P + v_v
        K = (P * x_i) / S
        beta = beta + K * error
        P = (1 - K * x_i) * P

        betas[i] = beta

    return pd.Series(betas, index=log_y.index)


def detect_regime(spread_df: pd.DataFrame, lookback: int = 63) -> pd.Series:
    """Classify each day into a trading regime based on spread behaviour:
    'normal', 'trending', 'volatile', or 'breakdown'. Ported verbatim —
    this is the equity-side regime detection, rule-based rather than
    learned. Distinct from the fresh K-Means regime classifier built for
    RegimeGatedTCNStrategy's Polymarket/order-book side (see
    apex-kmeans-regime-classifier-does-not-exist memory — that one never
    existed anywhere and had to be built from scratch; this one already
    did and is ported as-is)."""
    spread = spread_df["spread"].copy()
    regimes = pd.Series("normal", index=spread.index)

    short_std = spread.rolling(21).std()
    long_std = spread.rolling(126).std()
    vol_ratio = short_std / long_std

    slopes = spread.rolling(lookback).apply(
        lambda s: np.polyfit(np.arange(len(s)), s, 1)[0] if len(s) == lookback else np.nan,
        raw=True,
    )
    normalised_slope = slopes / spread.rolling(lookback).std()

    regimes[vol_ratio > 2.0] = "volatile"
    regimes[normalised_slope.abs() > 0.05] = "trending"

    ret_y = spread_df["log_y"].diff()
    ret_x = spread_df["log_x"].diff()
    rolling_corr = ret_y.rolling(30).corr(ret_x)
    regimes[rolling_corr < 0.4] = "breakdown"

    return regimes
