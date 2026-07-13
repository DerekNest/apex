import numpy as np
import pandas as pd

from common.spread_model import compute_spread, detect_regime


def _cointegrated_pair(n=200, seed=7):
    rng = np.random.default_rng(seed)
    common_walk = np.cumsum(rng.normal(0, 0.01, n))
    x = 100 * np.exp(common_walk + rng.normal(0, 0.002, n))
    y = 50 * np.exp(0.5 * common_walk + rng.normal(0, 0.002, n))
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.Series(y, index=idx), pd.Series(x, index=idx)


def test_compute_spread_produces_expected_columns():
    price_y, price_x = _cointegrated_pair()
    df = compute_spread(price_y, price_x, window=40, hedge_method="ols")
    for col in ["log_y", "log_x", "hedge_ratio", "spread", "spread_mean", "spread_std", "zscore", "zscore_smoothed"]:
        assert col in df.columns
    assert len(df) == len(price_y)


def test_compute_spread_hedge_ratio_recovers_true_beta_approximately():
    price_y, price_x = _cointegrated_pair(n=300)
    df = compute_spread(price_y, price_x, window=60, hedge_method="ols")
    # true relationship is log_y ~= 0.5 * log_x + noise
    late_hedge = df["hedge_ratio"].dropna().iloc[-20:].mean()
    assert 0.3 < late_hedge < 0.7


def test_compute_spread_rejects_unknown_hedge_method():
    price_y, price_x = _cointegrated_pair(n=50)
    try:
        compute_spread(price_y, price_x, hedge_method="not-a-method")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_kalman_hedge_method_runs_and_produces_finite_series():
    price_y, price_x = _cointegrated_pair(n=100)
    df = compute_spread(price_y, price_x, window=40, hedge_method="kalman")
    assert df["hedge_ratio"].notna().all()
    assert np.isfinite(df["hedge_ratio"]).all()


def test_detect_regime_labels_are_from_known_set():
    price_y, price_x = _cointegrated_pair(n=300)
    df = compute_spread(price_y, price_x, window=40, hedge_method="ols")
    regimes = detect_regime(df)
    assert set(regimes.unique()) <= {"normal", "trending", "volatile", "breakdown"}
    assert len(regimes) == len(df)
