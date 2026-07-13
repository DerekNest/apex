import pandas as pd

from validation.walk_forward import FoldResult, generate_wf_splits, run_walk_forward


def _dummy_index(n_years: int) -> pd.DatetimeIndex:
    return pd.date_range("2018-01-01", periods=n_years * 252, freq="D")


def test_generate_wf_splits_anchored_expanding_window():
    index = _dummy_index(5)  # 5 years: train=2y, test=1y -> folds at test-year boundaries
    splits = generate_wf_splits(index, train_years=2, test_years=1)
    assert len(splits) == 3  # years 3, 4, 5 each become one test fold
    for train_idx, test_idx in splits:
        assert len(train_idx) == 2 * 252
        assert len(test_idx) == 1 * 252
        assert train_idx[-1] < test_idx[0]


def test_generate_wf_splits_empty_when_not_enough_data():
    index = _dummy_index(2)  # need at least train+test = 3 years
    splits = generate_wf_splits(index, train_years=2, test_years=1)
    assert splits == []


def _make_fold_backtester(sharpe_by_fold: dict[int, float]):
    def backtest(fold_idx, train_idx, test_idx):
        sharpe = sharpe_by_fold.get(fold_idx, 0.0)
        equity = pd.Series([100_000.0, 100_000.0 * (1 + sharpe * 0.01)], index=[test_idx[0], test_idx[-1]])
        return FoldResult(
            fold=fold_idx + 1,
            train_start=str(train_idx[0].date()),
            train_end=str(train_idx[-1].date()),
            test_start=str(test_idx[0].date()),
            test_end=str(test_idx[-1].date()),
            metric_type="sharpe",
            metric_value=sharpe,
            n_trades=5,
            equity_curve=equity,
        )

    return backtest


def test_run_walk_forward_aggregates_across_folds():
    index = _dummy_index(5)
    backtester = _make_fold_backtester({0: 1.2, 1: 0.8, 2: -0.3})

    result = run_walk_forward(index, backtester, train_years=2, test_years=1)

    assert result["aggregate"]["n_folds"] == 3
    assert result["aggregate"]["n_folds_scored"] == 3
    assert abs(result["aggregate"]["mean_metric_value"] - (1.2 + 0.8 - 0.3) / 3) < 1e-9
    assert result["aggregate"]["total_trades"] == 15
    assert result["combined_equity"] is not None
    assert not result["combined_equity"].empty


def test_run_walk_forward_handles_no_splits():
    index = _dummy_index(2)
    backtester = _make_fold_backtester({})
    result = run_walk_forward(index, backtester, train_years=2, test_years=1)
    assert result["fold_results"] == []
    assert result["aggregate"] == {}
    assert result["combined_equity"] is None


def test_stitch_equity_curves_chain_links_folds():
    # 4 years: train=2y, test=1y -> exactly 2 folds, so each branch below
    # is unambiguous (5 years, as elsewhere in this file, produces 3).
    index = _dummy_index(4)

    def custom_backtest(fold_idx, train_idx, test_idx):
        if fold_idx == 0:
            equity = pd.Series([100.0, 200.0], index=[test_idx[0], test_idx[-1]])  # doubles
        else:
            equity = pd.Series([50.0, 25.0], index=[test_idx[0], test_idx[-1]])  # halves
        return FoldResult(
            fold=fold_idx + 1,
            train_start=str(train_idx[0].date()),
            train_end=str(train_idx[-1].date()),
            test_start=str(test_idx[0].date()),
            test_end=str(test_idx[-1].date()),
            metric_type="sharpe",
            metric_value=0.0,
            n_trades=1,
            equity_curve=equity,
        )

    result = run_walk_forward(index, custom_backtest, train_years=2, test_years=1, starting_capital=1000.0)
    assert result["aggregate"]["n_folds"] == 2
    combined = result["combined_equity"]
    assert combined.iloc[0] == 1000.0  # first fold starts at starting_capital
    assert combined.iloc[1] == 2000.0  # fold 1 doubled
    # fold 2 starts at fold 1's ending equity (2000) then halves -> 1000
    assert combined.iloc[-1] == 1000.0
