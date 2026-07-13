import numpy as np
import pandas as pd

from common.signal_generator import extract_trades, generate_signals, signal_stats


def _synthetic_spread_df(zscores: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(zscores), freq="D")
    z = pd.Series(zscores, index=idx)
    spread = z.cumsum() * 0.01  # arbitrary monotonic-ish spread series tied to z for a deterministic P&L direction
    return pd.DataFrame(
        {
            "zscore": z,
            "zscore_smoothed": z,
            "spread": spread,
            "log_y": spread,  # unused by generate_signals directly, present for shape completeness
            "log_x": spread * 0,
        },
        index=idx,
    )


def test_generate_signals_opens_and_closes_on_threshold_crossings():
    # z climbs past entry_z, holds, then reverts past exit_z
    zscores = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 2.3, 1.8, 1.2, 0.6, 0.3, 0.1] + [0.0] * 10
    df = _synthetic_spread_df(zscores)
    sig_df = generate_signals(df, entry_z=2.2, exit_z=0.5, stop_z=3.2)

    assert sig_df["trade_open"].any()
    assert sig_df["trade_close"].any()
    open_idx = sig_df.index[sig_df["trade_open"]][0]
    assert sig_df.loc[open_idx, "position"] == -1  # z crossed above +entry_z -> short spread


def test_generate_signals_stop_loss_fires_beyond_stop_z():
    zscores = [0.0, 1.0, 2.0, 2.5, 3.0, 3.5, 4.0] + [0.0] * 10
    df = _synthetic_spread_df(zscores)
    sig_df = generate_signals(df, entry_z=2.2, exit_z=0.5, stop_z=3.2)

    stop_hit_rows = sig_df[sig_df["trade_close"]]
    assert not stop_hit_rows.empty


def test_generate_signals_no_regime_breakdown_forces_flat():
    zscores = [0.0, 1.0, 2.0, 2.5, 2.6, 2.5, 2.4] + [2.3] * 10
    df = _synthetic_spread_df(zscores)
    regimes = pd.Series(["normal"] * 5 + ["breakdown"] * 12, index=df.index)
    sig_df = generate_signals(df, entry_z=2.2, exit_z=0.5, stop_z=3.2, regimes=regimes)

    breakdown_rows = sig_df.loc[regimes == "breakdown"]
    assert (breakdown_rows["position"] == 0).all()


def test_extract_trades_and_signal_stats_round_trip():
    zscores = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 2.3, 1.8, 1.2, 0.6, 0.3, 0.1] + [0.0] * 10
    df = _synthetic_spread_df(zscores)
    sig_df = generate_signals(df, entry_z=2.2, exit_z=0.5, stop_z=3.2)

    price_y = pd.Series(np.linspace(100, 110, len(df)), index=df.index)
    price_x = pd.Series(np.linspace(50, 55, len(df)), index=df.index)
    trades_df = extract_trades(sig_df, "Y/X", price_y, price_x)

    assert not trades_df.empty
    assert {"pair", "direction", "entry_date", "exit_date", "spread_pnl", "win"}.issubset(trades_df.columns)

    stats = signal_stats(sig_df, trades_df, "Y/X")
    assert stats["n_trades"] == len(trades_df)
    assert stats["pair"] == "Y/X"


def test_signal_stats_empty_trades_returns_zeroed_dict():
    zscores = [0.0] * 20
    df = _synthetic_spread_df(zscores)
    sig_df = generate_signals(df, entry_z=2.2, exit_z=0.5, stop_z=3.2)
    trades_df = extract_trades(sig_df, "Y/X", pd.Series(dtype=float), pd.Series(dtype=float))
    stats = signal_stats(sig_df, trades_df, "Y/X")
    assert stats["n_trades"] == 0
    assert stats["win_rate"] == 0.0
