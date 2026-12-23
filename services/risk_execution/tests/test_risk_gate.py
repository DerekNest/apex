import pytest

from datetime import datetime, timedelta, timezone

from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from common.validation_contracts import StrategyStatus
from risk_execution.risk_gate import EquityTrailingStats, RiskGate

NOW = datetime.now(timezone.utc)


def _equity_signal(ticker_y="GS", ticker_x="C", hedge_ratio=0.9, z=2.5, strategy_id="statarb"):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, "test"),
        idempotency_key="test",
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[
            SignalLeg(instrument=Instrument(symbol=ticker_y, asset_class="equity", venue="alpaca"), direction=Direction.SHORT),
            SignalLeg(
                instrument=Instrument(symbol=ticker_x, asset_class="equity", venue="alpaca"),
                direction=Direction.LONG,
                weight=hedge_ratio,
            ),
        ],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=z, supporting_metrics={"hedge_ratio": hedge_ratio}),
        horizon=timedelta(days=5),
    )


def _binary_signal(market_id="0xabc", p_model=0.6, p_market=0.45, strategy_id="regime_gated_tcn"):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, "test"),
        idempotency_key="test",
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[SignalLeg(instrument=Instrument(symbol=market_id, asset_class="prediction_market", venue="polymarket"), direction=Direction.LONG)],
        confidence=0.7,
        statistical_basis=StatisticalBasis(
            type=StatisticalBasisType.MODEL_PROBABILITY, value=p_model, supporting_metrics={"p_market": p_market}
        ),
        horizon=timedelta(days=1),
    )


def _stats():
    return EquityTrailingStats(win_rate=0.55, avg_win=0.02, avg_loss=-0.015)


def test_shadow_status_blocks_sizing():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.SHADOW, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "shadow" in decision.reason


def test_benched_status_blocks_sizing():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.BENCHED, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved


def test_candidate_and_validating_also_block_sizing():
    gate = RiskGate(equity=100_000.0)
    for status in (StrategyStatus.CANDIDATE, StrategyStatus.VALIDATING):
        decision = gate.evaluate_signal(_equity_signal(), status, equity_stats=_stats(), price_y=100.0, price_x=50.0)
        assert not decision.approved


def test_unregistered_strategy_blocks_sizing():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), None, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "not registered" in decision.reason


def test_live_equity_signal_sizes_successfully():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(hedge_ratio=0.8), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert decision.approved
    assert decision.sizing.shares_x * 50.0 == pytest.approx(0.8 * decision.sizing.shares_y * 100.0)  # dollar hedge
    assert "strategy_status_live" in decision.risk_checks_passed


def test_live_equity_signal_without_stats_gets_bootstrap_size():
    """A pair with no trade history must still be able to place its first
    trade — otherwise it can never build the history Kelly needs."""
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, price_y=100.0, price_x=50.0)
    assert decision.approved
    assert decision.sizing.notional_y == pytest.approx(1_000.0)  # 1% of equity, not Kelly
    assert decision.sizing.kelly_fraction == 0.0


def test_pair_that_has_never_lost_keeps_bootstrap_size():
    gate = RiskGate(equity=100_000.0)
    stats = EquityTrailingStats(win_rate=1.0, avg_win=40.0, avg_loss=0.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=stats, price_y=100.0, price_x=50.0)
    assert decision.approved
    assert decision.sizing.kelly_fraction == 0.0


def test_pair_with_history_and_no_wins_is_rejected():
    gate = RiskGate(equity=100_000.0)
    stats = EquityTrailingStats(win_rate=0.0, avg_win=0.0, avg_loss=-30.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=stats, price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "no positive edge" in decision.reason


def test_live_equity_signal_without_hedge_leg_price_rejected():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "hedge" in decision.reason


def test_buy_no_signal_is_sized_on_the_no_contract():
    """SHORT = buy NO. Model says YES is 30% likely, market prices it at
    50%: the NO contract costs 0.50 and wins 70% of the time — the mirror
    image of a YES bet at p_model=0.70, p_market=0.50, and it must size
    the same. It used to be rejected as negative Kelly."""
    gate = RiskGate(equity=10_000.0)
    no_signal = _binary_signal(p_model=0.30, p_market=0.50)
    no_signal.legs[0].direction = Direction.SHORT
    no_decision = gate.evaluate_signal(no_signal, StrategyStatus.LIVE)
    yes_decision = gate.evaluate_signal(_binary_signal(p_model=0.70, p_market=0.50), StrategyStatus.LIVE)
    assert no_decision.approved
    assert no_decision.sizing.position_size_usd == yes_decision.sizing.position_size_usd
    assert no_decision.sizing.kelly_fraction == pytest.approx(yes_decision.sizing.kelly_fraction)


def test_live_equity_signal_without_price_rejected():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats())
    assert not decision.approved
    assert "price" in decision.reason


def test_live_binary_signal_sizes_using_signal_own_probabilities():
    gate = RiskGate(equity=10_000.0)
    decision = gate.evaluate_signal(_binary_signal(p_model=0.60, p_market=0.45), StrategyStatus.LIVE)
    assert decision.approved
    assert decision.sizing.position_size_usd == 500.0  # matches the reproduced validate_risk.py case


def test_blacklisted_pair_blocked_even_when_live():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(ticker_y="O", ticker_x="AVB"), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "blacklisted" in decision.reason


def test_drawdown_halt_blocks_new_positions():
    gate = RiskGate(equity=100_000.0, dd_soft_limit=0.06, dd_hard_limit=0.12)
    gate.record_realized_pnl(-15_000.0)  # past the hard limit, before any signal was evaluated
    assert gate.equity == 85_000.0
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "drawdown" in decision.reason


def test_correlated_group_cap_blocks_third_pair_on_same_ticker():
    gate = RiskGate(equity=1_000_000.0)
    gate.record_position_opened(["GS", "C"], notional=10_000.0)
    gate.record_position_opened(["GS", "WFC"], notional=10_000.0)

    decision = gate.evaluate_signal(
        _equity_signal(ticker_y="GS", ticker_x="BAC"), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0
    )
    assert not decision.approved
    assert "correlated" in decision.reason.lower() or "GS" in decision.reason


def test_portfolio_max_exposure_blocks_when_near_cap():
    gate = RiskGate(equity=100_000.0, portfolio_max_exposure_pct=0.80)
    gate.record_position_opened(["AAA", "BBB"], notional=79_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "exposure" in decision.reason


def test_record_position_closed_frees_exposure_and_correlated_capacity():
    gate = RiskGate(equity=100_000.0, portfolio_max_exposure_pct=0.80)
    gate.record_position_opened(["AAA", "BBB"], notional=79_000.0)
    assert not gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0).approved

    gate.record_position_closed(["AAA", "BBB"], notional=79_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0, price_x=50.0)
    assert decision.approved


def test_exposure_cap_counts_both_legs():
    """Bootstrap size is $1,000 of Y plus $900 of X, about $1,890 after
    rounding. $1,500 of room fits the Y leg alone but not the pair."""
    gate = RiskGate(equity=100_000.0, portfolio_max_exposure_pct=0.80)
    gate.record_position_opened(["AAA", "BBB"], notional=78_500.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, price_y=100.0, price_x=50.0)
    assert not decision.approved
    assert "exposure" in decision.reason


def test_closing_releases_exactly_what_opening_recorded():
    gate = RiskGate(equity=100_000.0)
    gate.record_position_opened(["GS", "C"], notional=1_900.0, position_id="a")
    gate.record_position_opened(["PSX", "VLO"], notional=1_600.0, position_id="b")
    gate.record_position_closed(["GS", "C"], notional=1_950.0, position_id="a")  # filled away from the quote
    assert gate.current_exposure == 1_600.0


def test_short_leg_is_whole_shares_and_still_hedged():
    gate = RiskGate(equity=100_000.0)
    signal = _equity_signal()
    signal.legs[0].direction, signal.legs[1].direction = Direction.SHORT, Direction.LONG
    sizing = gate.evaluate_signal(signal, StrategyStatus.LIVE, price_y=450.0, price_x=60.0).sizing
    assert sizing.shares_y == 2.0
    assert sizing.shares_x * 60.0 == pytest.approx(0.9 * sizing.shares_y * 450.0)
