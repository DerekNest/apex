"""A walk-forward `FoldBacktester` (validation/walk_forward.py) for
StatArbStrategy's pair universe.

**Explicitly scoped — read before assuming this reproduces the original
backtest.** Reuses common/spread_model.py (real, ported hedge-ratio/z-score
math) and common/signal_generator.py (real, ported entry/exit/stop rules)
against the FIXED pair universe in
signal_service/strategies/data/live_ranked_pairs.csv. Two things the
original StatisticalArbitrageEngine/walk_forward.py did that this does
NOT:

1. **No per-fold pair re-screening.** The original re-ran cointegration/
   ADF/Chow tests on each fold's train window (pair_screener.py) — a pair
   that stops cointegrating gets dropped before the test window even
   starts. This version tests the SAME fixed pair list in every fold, so
   it can't catch "pair X's relationship broke down starting fold 3" the
   way the original could — fold 3 would still trade pair X regardless.
   Not silently glossed over: screening is real, unported work
   (pair_screener.py's cointegration/ADF/Chow-test stack).
2. **No portfolio-level backtester.** The original's `PairsBacktester`
   (backtester.py) and risk_manager.py apply position sizing, transaction
   costs, and circuit breakers — that's Phase 4's (Risk & Execution)
   territory per ARCHITECTURE.md §1.4, not Validation's. This module marks
   each trade's spread P&L to its exit date and sums across pairs for a
   simple, cost-free daily equity curve instead — good enough to score
   "is the raw signal-generation edge OOS-positive," not a production
   portfolio simulation.

The train-tail-seeded test-window z-score construction (`_seeded_test_spread`)
IS ported faithfully from the original's `run_fold` — that's genuine,
load-bearing look-ahead-bias prevention (fit the hedge ratio on train only,
warm up the test window's rolling stats from the train tail rather than
burning the first `window` test bars on NaN z-scores), not a simplification.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from common.signal_generator import extract_trades, generate_signals
from common.spread_model import compute_spread, detect_regime
from validation.metrics import annualized_sharpe
from validation.walk_forward import FoldResult

DEFAULT_PAIRS_CSV = Path(__file__).parent.parent / "signal_service" / "strategies" / "data" / "live_ranked_pairs.csv"
ZSCORE_WINDOW = 40
HEDGE_METHOD = "ols"
MIN_TEST_SPREAD_ROWS = 20


@dataclass
class _PairConfig:
    pair_name: str
    ticker_y: str
    ticker_x: str


def _load_pairs(csv_path: Path) -> list[_PairConfig]:
    with open(csv_path, newline="") as f:
        return [_PairConfig(row["pair"], row["ticker_y"], row["ticker_x"]) for row in csv.DictReader(f)]


def _seeded_test_spread(
    train_prices: pd.DataFrame,
    test_prices: pd.DataFrame,
    ticker_y: str,
    ticker_x: str,
    window: int,
    hedge_method: str,
) -> pd.DataFrame | None:
    """Fit the hedge ratio on TRAIN only, apply it to TEST with the test
    window's rolling z-score warmed up from the train tail — ported from
    walk_forward.py's `run_fold` ("KEY: hedge ratio estimated on train,
    applied to test prices — this is what prevents look-ahead bias").
    """
    train_spread_df = compute_spread(train_prices[ticker_y], train_prices[ticker_x], window=window, hedge_method=hedge_method)
    if train_spread_df.empty or train_spread_df["hedge_ratio"].isna().all():
        return None
    fixed_hedge = float(train_spread_df["hedge_ratio"].dropna().iloc[-1])

    seed_bars = window
    train_tail_y = np.log(train_prices[ticker_y].iloc[-seed_bars:])
    train_tail_x = np.log(train_prices[ticker_x].iloc[-seed_bars:])
    test_log_y = np.log(test_prices[ticker_y])
    test_log_x = np.log(test_prices[ticker_x])

    combined_log_y = pd.concat([train_tail_y, test_log_y])
    combined_log_x = pd.concat([train_tail_x, test_log_x])
    combined_spread = combined_log_y - fixed_hedge * combined_log_x

    spread_mean_full = combined_spread.rolling(window, min_periods=window // 2).mean()
    spread_std_full = combined_spread.rolling(window, min_periods=window // 2).std().replace(0, np.nan)
    zscore_full = (combined_spread - spread_mean_full) / spread_std_full
    zscore_sm_full = zscore_full.ewm(span=3, adjust=False).mean()

    test_idx_set = set(test_prices.index)
    mask = combined_spread.index.isin(test_idx_set)

    test_spread_df = pd.DataFrame(
        {
            "log_y": combined_log_y[mask],
            "log_x": combined_log_x[mask],
            "hedge_ratio": fixed_hedge,
            "spread": combined_spread[mask],
            "spread_mean": spread_mean_full[mask],
            "spread_std": spread_std_full[mask],
            "zscore": zscore_full[mask],
            "zscore_smoothed": zscore_sm_full[mask],
        }
    ).dropna(subset=["zscore_smoothed"])

    return test_spread_df if len(test_spread_df) >= MIN_TEST_SPREAD_ROWS else None


def _trades_to_daily_pnl(trades_df: pd.DataFrame, index: pd.DatetimeIndex) -> pd.Series:
    """Marks each trade's spread P&L to its exit date — see module
    docstring point 2 on why this isn't a real portfolio simulation."""
    daily = pd.Series(0.0, index=index)
    for _, trade in trades_df.iterrows():
        exit_date = pd.Timestamp(trade["exit_date"])
        if exit_date in daily.index:
            daily.loc[exit_date] += trade["spread_pnl"]
    return daily


def make_statarb_fold_backtester(
    prices: pd.DataFrame,
    pairs_csv_path: Path = DEFAULT_PAIRS_CSV,
    window: int = ZSCORE_WINDOW,
    hedge_method: str = HEDGE_METHOD,
    starting_capital: float = 100_000.0,
):
    """Returns a `FoldBacktester` closure bound to `prices` (the full
    price history the caller supplies — real daily bars in production,
    synthetic in tests) and the fixed pair universe in `pairs_csv_path`."""
    pairs = _load_pairs(pairs_csv_path)

    def backtest(fold_idx: int, train_idx: pd.DatetimeIndex, test_idx: pd.DatetimeIndex) -> FoldResult:
        train_prices = prices.loc[train_idx]
        test_prices = prices.loc[test_idx]

        all_trades = []
        for pair in pairs:
            if pair.ticker_y not in prices.columns or pair.ticker_x not in prices.columns:
                continue
            test_spread_df = _seeded_test_spread(train_prices, test_prices, pair.ticker_y, pair.ticker_x, window, hedge_method)
            if test_spread_df is None:
                continue

            regimes = detect_regime(test_spread_df)
            sig_df = generate_signals(test_spread_df, regimes=regimes)
            trades_df = extract_trades(sig_df, pair.pair_name, test_prices[pair.ticker_y], test_prices[pair.ticker_x])
            if not trades_df.empty:
                all_trades.append(trades_df)

        empty_result = FoldResult(
            fold=fold_idx + 1,
            train_start=str(train_idx[0].date()),
            train_end=str(train_idx[-1].date()),
            test_start=str(test_idx[0].date()),
            test_end=str(test_idx[-1].date()),
            metric_type="sharpe",
            metric_value=float("nan"),
            n_trades=0,
            equity_curve=None,
        )
        if not all_trades:
            return empty_result

        combined_trades = pd.concat(all_trades, ignore_index=True)
        daily_pnl = _trades_to_daily_pnl(combined_trades, test_idx)
        # spread_pnl is in log-spread units; scaling by starting_capital
        # treats "1.0 unit of log-spread P&L" as "100% of capital" per
        # trade — a crude, explicit simplification, not a real
        # position-sizing model (Phase 4's job, not ported here).
        equity_curve = starting_capital + daily_pnl.cumsum() * starting_capital

        daily_returns = equity_curve.pct_change().dropna()
        sharpe = annualized_sharpe(daily_returns)

        return FoldResult(
            fold=fold_idx + 1,
            train_start=str(train_idx[0].date()),
            train_end=str(train_idx[-1].date()),
            test_start=str(test_idx[0].date()),
            test_end=str(test_idx[-1].date()),
            metric_type="sharpe",
            metric_value=sharpe,
            n_trades=len(combined_trades),
            equity_curve=equity_curve,
        )

    return backtest
