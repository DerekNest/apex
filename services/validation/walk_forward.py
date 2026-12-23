"""Shared walk-forward harness — the strategy-agnostic pieces ported
(close to verbatim) from StatisticalArbitrageEngine/walk_forward.py:
`generate_wf_splits` (rolling fixed-length train/test date splitting)
and `_stitch_equity_curves` (chain-link per-fold equity curves into one
continuous OOS curve).

**Scope note — what's NOT ported here, and why.** walk_forward.py's
`run_fold` is StatArb-specific: it re-screens pairs on the train window
(pair_screener.py), fits hedge ratios, and runs a full portfolio backtest
with circuit breakers (backtester.py, risk_manager.py). None of that is
generic across strategy types, and the circuit-breaker/portfolio-risk
pieces are Phase 4's territory (ARCHITECTURE.md §1.4 — Risk & Execution),
not Validation's. So this module defines a `FoldBacktester` protocol
instead of porting `run_fold` itself: each strategy supplies its own
"run one fold, return a FoldResult" callable — see
validation/statarb_fold_backtest.py for the one built so far, which reuses
common/spread_model.py + common/signal_generator.py but explicitly does
NOT re-screen pairs per fold (that's a known, documented gap, not a
silent shortcut — see that module's docstring). `run_walk_forward` here
only depends on the `FoldBacktester` callable's return shape; it has no
idea what a "pair" or a "hedge ratio" is.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class FoldResult:
    fold: int
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    metric_type: str  # "sharpe" | "brier" | "accuracy" — matches ValidationResult.metric_type
    metric_value: float
    n_trades: int
    equity_curve: pd.Series | None = None  # only meaningful for Sharpe-scored strategies


class FoldBacktester(Protocol):
    def __call__(self, fold_idx: int, train_idx: pd.DatetimeIndex, test_idx: pd.DatetimeIndex) -> FoldResult: ...


def generate_wf_splits(
    index: pd.DatetimeIndex,
    train_years: int = 2,
    test_years: int = 1,
) -> list[tuple[pd.DatetimeIndex, pd.DatetimeIndex]]:
    """Rolling window (the original calls it "anchored expanding", but
    the train start moves too, so the train length is fixed): the train
    window slides forward by
    test_years each fold. Returns list of (train_dates, test_dates)
    tuples. Ported verbatim from walk_forward.py."""
    splits = []
    train_days = int(train_years * 252)
    test_days = int(test_years * 252)

    start = 0
    while True:
        train_end = start + train_days
        test_end = train_end + test_days

        if test_end > len(index):
            break

        train_idx = index[start:train_end]
        test_idx = index[train_end:test_end]
        splits.append((train_idx, test_idx))
        start += test_days

    logger.info("generated %d walk-forward folds", len(splits))
    for i, (tr, te) in enumerate(splits):
        logger.info("fold %d: train %s→%s | test %s→%s", i + 1, tr[0].date(), tr[-1].date(), te[0].date(), te[-1].date())
    return splits


def run_walk_forward(
    index: pd.DatetimeIndex,
    fold_backtester: FoldBacktester,
    train_years: int = 2,
    test_years: int = 1,
    starting_capital: float = 100_000.0,
) -> dict:
    """Runs every fold through `fold_backtester` and aggregates results.
    Strategy-agnostic — see module docstring."""
    splits = generate_wf_splits(index, train_years, test_years)
    if not splits:
        logger.warning("not enough data for walk-forward splits (need >= %d years)", train_years + test_years)
        return {"fold_results": [], "aggregate": {}, "combined_equity": None}

    fold_results = [fold_backtester(i, train_idx, test_idx) for i, (train_idx, test_idx) in enumerate(splits)]

    equity_curves = [r.equity_curve for r in fold_results if r.equity_curve is not None and not r.equity_curve.empty]
    combined_equity = _stitch_equity_curves(equity_curves, starting_capital) if equity_curves else None

    valid = [r for r in fold_results if r.n_trades > 0]
    aggregate = {
        "n_folds": len(fold_results),
        "n_folds_scored": len(valid),
        "mean_metric_value": (sum(r.metric_value for r in valid) / len(valid)) if valid else float("nan"),
        "total_trades": sum(r.n_trades for r in fold_results),
    }

    return {"fold_results": fold_results, "aggregate": aggregate, "combined_equity": combined_equity}


def _stitch_equity_curves(equity_curves: list[pd.Series], starting_capital: float) -> pd.Series:
    """Join per-fold equity curves into a single continuous OOS equity
    curve, chain-linking so each fold starts at the ending equity of the
    previous. Ported verbatim (with CFG.risk.capital replaced by an
    explicit `starting_capital` parameter — this module has no global
    config object to read from)."""
    pieces = []
    running_equity = starting_capital

    for series in equity_curves:
        start_val = float(series.iloc[0])
        if start_val <= 0:
            continue
        scaled = (series / start_val) * running_equity
        running_equity = float(scaled.iloc[-1])
        pieces.append(scaled)

    if not pieces:
        return pd.Series(dtype=float)

    combined = pd.concat(pieces)
    combined = combined[~combined.index.duplicated(keep="last")]
    return combined
