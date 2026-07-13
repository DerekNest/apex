import csv

import numpy as np
import pandas as pd

from validation.statarb_fold_backtest import DEFAULT_PAIRS_CSV, make_statarb_fold_backtester
from validation.walk_forward import run_walk_forward


def _load_universe_tickers() -> list[str]:
    tickers = set()
    with open(DEFAULT_PAIRS_CSV, newline="") as f:
        for row in csv.DictReader(f):
            tickers.add(row["ticker_y"])
            tickers.add(row["ticker_x"])
    return sorted(tickers)


def _synthetic_universe_prices(n_years: int = 5, seed: int = 5) -> pd.DataFrame:
    """One shared market factor + per-ticker idiosyncratic noise, so every
    pair in the real universe has *some* co-movement (real cointegration
    quality isn't the point here — this just needs to exercise the fold
    backtester's wiring end-to-end without every pair silently producing
    an empty spread)."""
    tickers = _load_universe_tickers()
    n_days = n_years * 252
    idx = pd.date_range("2018-01-01", periods=n_days, freq="D")
    rng = np.random.default_rng(seed)

    market_factor = np.cumsum(rng.normal(0, 0.006, n_days))
    data = {}
    for ticker in tickers:
        loading = rng.uniform(0.5, 1.0)
        idiosyncratic = np.cumsum(rng.normal(0, 0.004, n_days))
        base_price = rng.uniform(30, 300)
        data[ticker] = base_price * np.exp(loading * market_factor + idiosyncratic)

    return pd.DataFrame(data, index=idx)


def test_fold_backtester_produces_scored_folds_end_to_end():
    prices = _synthetic_universe_prices()
    backtester = make_statarb_fold_backtester(prices, starting_capital=100_000.0)

    result = run_walk_forward(prices.index, backtester, train_years=2, test_years=1)

    assert result["aggregate"]["n_folds"] >= 1
    for fold_result in result["fold_results"]:
        assert fold_result.metric_type == "sharpe"
        # either scored with trades, or the honest empty-fold NaN — never
        # a crash / malformed result
        if fold_result.n_trades > 0:
            assert fold_result.equity_curve is not None
            assert not np.isnan(fold_result.metric_value)
        else:
            assert np.isnan(fold_result.metric_value)


def test_fold_backtester_skips_pairs_missing_from_price_universe():
    tickers = _load_universe_tickers()[:6]  # only a small subset of the real universe
    n_days = 3 * 252
    idx = pd.date_range("2018-01-01", periods=n_days, freq="D")
    rng = np.random.default_rng(1)
    market_factor = np.cumsum(rng.normal(0, 0.006, n_days))
    data = {t: 100 * np.exp(market_factor + np.cumsum(rng.normal(0, 0.004, n_days))) for t in tickers}
    prices = pd.DataFrame(data, index=idx)

    backtester = make_statarb_fold_backtester(prices, starting_capital=100_000.0)
    # should not raise despite most of the CSV's pairs having no price data
    result = run_walk_forward(prices.index, backtester, train_years=2, test_years=1)
    assert "aggregate" in result
