import numpy as np
import pandas as pd
import pytest

from validation.metrics import annualized_sharpe, brier_score


def test_annualized_sharpe_zero_on_empty_series():
    assert annualized_sharpe(pd.Series(dtype=float)) == 0.0


def test_annualized_sharpe_zero_on_constant_returns():
    assert annualized_sharpe(pd.Series([0.001] * 10)) == 0.0


def test_annualized_sharpe_positive_for_consistently_positive_returns():
    rng = np.random.default_rng(0)
    returns = pd.Series(rng.normal(0.001, 0.005, 500))
    sharpe = annualized_sharpe(returns)
    assert sharpe > 0


def test_annualized_sharpe_negative_for_consistently_negative_returns():
    rng = np.random.default_rng(0)
    returns = pd.Series(rng.normal(-0.001, 0.005, 500))
    sharpe = annualized_sharpe(returns)
    assert sharpe < 0


def test_brier_score_perfect_predictions_score_zero():
    assert brier_score([1.0, 0.0, 1.0], [1.0, 0.0, 1.0]) == 0.0


def test_brier_score_worst_case_predictions_score_one():
    assert brier_score([1.0, 0.0], [0.0, 1.0]) == 1.0


def test_brier_score_uncertain_predictions_score_quarter():
    assert brier_score([0.5, 0.5], [1.0, 0.0]) == 0.25


def test_brier_score_empty_returns_nan():
    assert np.isnan(brier_score([], []))


def test_brier_score_length_mismatch_raises():
    with pytest.raises(ValueError):
        brier_score([0.5, 0.5], [1.0])
