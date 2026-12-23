import pytest

from common.kelly_sizing import (
    DrawdownMonitor,
    binary_kelly_size,
    compute_trade_cost,
    round_short_leg,
    size_equity_bootstrap,
    size_equity_position,
    spread_kelly_size,
    volatility_target_size,
)

# ---------------------------------------------------------------------------
# Binary Kelly — reproducing validate_risk.py's own hand-verified self-test
# cases exactly, not just generic sanity checks, so a porting slip (wrong
# formula, wrong cap ordering) would fail a known number, not slide through
# a "looks about right" assertion.
# ---------------------------------------------------------------------------


def test_binary_kelly_normal_approval_hits_pct_cap():
    # p=0.60, p_market=0.45, b=1/0.45-1≈1.222, f*=(1.222*0.60-0.40)/1.222≈0.272
    # half-kelly = 0.5*0.272*10000 = $1360, capped at 5% of $10k = $500
    d = binary_kelly_size(p_model=0.60, p_market=0.45, bankroll=10_000.0)
    assert d.approved
    assert d.position_size_usd == 500.0


def test_binary_kelly_small_bankroll_uses_pct_cap():
    # 5% of $1000 = $50 — above the $5 dust floor, below the $500 USD cap
    d = binary_kelly_size(p_model=0.60, p_market=0.45, bankroll=1_000.0)
    assert d.approved
    assert d.position_size_usd == 50.0


def test_binary_kelly_thin_edge_above_dust_floor():
    # edge = 0.045 (just above the 0.04 min-edge callers are expected to
    # pre-filter on): p_model=0.495, p_market=0.45, b=1/0.45-1=1.2222,
    # f*=(1.2222*0.495-0.505)/1.2222=0.08182 (precisely — the source
    # file's own inline comment rounds this to "≈0.091", which is off;
    # its test itself only asserts approval, not a specific dollar
    # figure, so this recomputes the exact value rather than trusting
    # that rounded comment). half-kelly = 0.5*0.08182*600 = $24.55
    d = binary_kelly_size(p_model=0.495, p_market=0.45, bankroll=600.0)
    assert d.approved
    assert abs(d.position_size_usd - 24.55) < 0.01


def test_binary_kelly_negative_edge_rejected():
    d = binary_kelly_size(p_model=0.35, p_market=0.45, bankroll=10_000.0)
    assert not d.approved
    assert "no positive edge" in d.rejection_reason


def test_binary_kelly_market_at_par_rejected():
    d = binary_kelly_size(p_model=0.99, p_market=1.0, bankroll=10_000.0)
    assert not d.approved
    assert "decimal_odds" in d.rejection_reason


def test_binary_kelly_dust_order_rejected():
    # thin edge, tiny bankroll -> sized position below $5 floor
    d = binary_kelly_size(p_model=0.46, p_market=0.45, bankroll=50.0)
    assert not d.approved
    assert "dust" in d.rejection_reason


# ---------------------------------------------------------------------------
# Equity / spread Kelly
# ---------------------------------------------------------------------------


def test_spread_kelly_positive_edge():
    f = spread_kelly_size(win_rate=0.55, avg_win=0.02, avg_loss=-0.015, kelly_fraction=0.5)
    assert 0.0 < f <= 0.25


def test_spread_kelly_capped_at_quarter():
    f = spread_kelly_size(win_rate=0.9, avg_win=0.05, avg_loss=-0.001, kelly_fraction=1.0)
    assert f == 0.25


def test_spread_kelly_no_edge_returns_zero():
    assert spread_kelly_size(win_rate=0.3, avg_win=0.01, avg_loss=-0.02) == 0.0
    assert spread_kelly_size(win_rate=0.5, avg_win=0.0, avg_loss=-0.01) == 0.0
    assert spread_kelly_size(win_rate=0.5, avg_win=0.01, avg_loss=0.0) == 0.0  # avg_loss must be negative


def test_size_equity_position_approved_and_dollar_neutral():
    d = size_equity_position(
        equity=100_000.0,
        win_rate=0.55,
        avg_win=0.02,
        avg_loss=-0.015,
        hedge_ratio=0.8,
        price_y=100.0,
        price_x=25.0,
        risk_per_trade=0.015,
        dd_scale=1.0,
    )
    assert d.approved
    assert d.notional_y <= 100_000.0 * 0.25
    # The hedge ratio scales dollars, not shares: $0.80 of X per $1 of Y,
    # whatever the two share prices are.
    assert d.shares_x * 25.0 == pytest.approx(0.8 * d.shares_y * 100.0)


def test_size_equity_position_hedges_in_dollars_when_prices_differ():
    """The real GS/C case that exposed the old share-count hedge: GS
    ~$1054, C ~$139, hedge 0.9. The old formula shorted ~$4.7k of C
    against ~$39.8k of GS."""
    d = size_equity_position(
        equity=1_000_000.0,
        win_rate=0.6,
        avg_win=100.0,
        avg_loss=-80.0,
        hedge_ratio=0.9,
        price_y=1053.96,
        price_x=138.78,
        risk_per_trade=0.015,
        dd_scale=1.0,
    )
    assert d.approved
    assert (d.shares_x * 138.78) / (d.shares_y * 1053.96) == pytest.approx(0.9)


def test_size_equity_position_rejects_missing_hedge_leg_price():
    d = size_equity_position(
        equity=100_000.0, win_rate=0.55, avg_win=0.02, avg_loss=-0.015, hedge_ratio=0.8, price_y=100.0, risk_per_trade=0.015, dd_scale=1.0
    )
    assert not d.approved
    assert "hedge" in d.rejection_reason


def test_size_equity_bootstrap_is_small_fixed_and_hedged():
    d = size_equity_bootstrap(equity=100_000.0, hedge_ratio=0.9, price_y=1000.0, price_x=100.0, dd_scale=1.0)
    assert d.approved
    assert d.notional_y == pytest.approx(1_000.0)  # 1% of equity
    assert d.kelly_fraction == 0.0  # marks it as not Kelly-sized
    assert d.shares_x * 100.0 == pytest.approx(0.9 * d.notional_y)


def test_size_equity_bootstrap_respects_drawdown_scale_and_dust_floor():
    half = size_equity_bootstrap(equity=100_000.0, hedge_ratio=1.0, price_y=100.0, price_x=100.0, dd_scale=0.6)
    assert half.approved and half.notional_y == pytest.approx(600.0)
    dust = size_equity_bootstrap(equity=100_000.0, hedge_ratio=1.0, price_y=100.0, price_x=100.0, dd_scale=0.4)
    assert not dust.approved
    assert "dust" in dust.rejection_reason


def test_size_equity_position_rejects_dust():
    d = size_equity_position(
        equity=100.0,  # tiny equity -> notional well under $500 floor
        win_rate=0.55,
        avg_win=0.02,
        avg_loss=-0.015,
        hedge_ratio=1.0,
        price_y=100.0,
        price_x=100.0,
        risk_per_trade=0.015,
        dd_scale=1.0,
    )
    assert not d.approved
    assert "dust" in d.rejection_reason


def test_size_equity_position_scaled_to_zero_by_drawdown_halt():
    d = size_equity_position(
        equity=100_000.0,
        win_rate=0.55,
        avg_win=0.02,
        avg_loss=-0.015,
        hedge_ratio=1.0,
        price_y=100.0,
        price_x=100.0,
        risk_per_trade=0.015,
        dd_scale=0.0,  # drawdown monitor has halted trading
    )
    assert not d.approved


def test_volatility_target_size_scales_inversely_with_vol():
    low_vol_shares = volatility_target_size(capital=100_000.0, spread_daily_vol=0.005, n_pairs=5, price_y=100.0)
    high_vol_shares = volatility_target_size(capital=100_000.0, spread_daily_vol=0.02, n_pairs=5, price_y=100.0)
    assert low_vol_shares > high_vol_shares


def test_compute_trade_cost_scales_with_notional():
    small = compute_trade_cost(10_000.0, 8_000.0)
    large = compute_trade_cost(100_000.0, 80_000.0)
    assert large > small


# ---------------------------------------------------------------------------
# Drawdown monitor
# ---------------------------------------------------------------------------


def test_drawdown_monitor_full_size_when_flat():
    dm = DrawdownMonitor(soft_limit=0.10, hard_limit=0.20)
    assert dm.update(100_000.0) == 1.0
    assert dm.update(101_000.0) == 1.0  # new peak, still no drawdown


def test_drawdown_monitor_linear_scale_between_soft_and_hard():
    dm = DrawdownMonitor(soft_limit=0.10, hard_limit=0.20)
    dm.update(100_000.0)
    scale = dm.update(85_000.0)  # 15% drawdown -> halfway between soft and hard
    assert 0.4 < scale < 0.6


def test_drawdown_monitor_halts_at_hard_limit():
    dm = DrawdownMonitor(soft_limit=0.10, hard_limit=0.20)
    dm.update(100_000.0)
    scale = dm.update(75_000.0)  # 25% drawdown, past hard limit
    assert scale == 0.0
    assert dm.halted


def test_drawdown_monitor_recovers_with_hysteresis():
    dm = DrawdownMonitor(soft_limit=0.10, hard_limit=0.20)
    dm.update(100_000.0)
    dm.update(75_000.0)  # halt
    assert dm.halted

    # equity partially recovers but drawdown from ORIGINAL peak is still
    # above soft_limit/2 -> stays halted (hysteresis, not instant resume)
    scale = dm.update(93_000.0)  # dd = 7% < soft_limit(10%) but peak_equity check uses new peak...
    # peak_equity updates to max(100_000, 93_000) = 100_000 still, dd = 7% < soft/2=5%? No: 7% > 5%
    assert scale == 0.0

    # equity recovers further, dd from peak drops below soft_limit/2 = 5%
    scale = dm.update(96_000.0)  # dd = 4% < 5%
    assert not dm.halted
    assert scale == 1.0


def test_non_positive_hedge_ratio_is_rejected():
    for hedge_ratio in (0.0, -0.4):
        boot = size_equity_bootstrap(equity=100_000.0, hedge_ratio=hedge_ratio, price_y=100.0, price_x=100.0, dd_scale=1.0)
        assert not boot.approved
        assert "not positive" in boot.rejection_reason


def test_round_short_leg_keeps_the_dollar_hedge():
    raw = size_equity_bootstrap(equity=100_000.0, hedge_ratio=0.9, price_y=450.0, price_x=60.0, dd_scale=1.0)
    d = round_short_leg(raw, y_is_short=True)
    assert d.shares_y == 2.0  # $1,000 / $450 = 2.22 shares, rounded down
    assert d.shares_x * 60.0 == pytest.approx(0.9 * d.shares_y * 450.0)
    assert d.notional_y == pytest.approx(900.0)
    assert d.gross_notional == pytest.approx(900.0 * 1.9)


def test_round_short_leg_rejects_a_pair_whose_short_leg_rounds_to_zero():
    """GS near $1,054 is more than the $1,000 bootstrap leg."""
    raw = size_equity_bootstrap(equity=100_000.0, hedge_ratio=0.9, price_y=1053.96, price_x=138.78, dd_scale=1.0)
    assert raw.approved
    d = round_short_leg(raw, y_is_short=True)
    assert not d.approved
    assert "rounds to zero" in d.rejection_reason
    assert round_short_leg(raw, y_is_short=False).shares_x == 6.0  # shorting C instead is fine
