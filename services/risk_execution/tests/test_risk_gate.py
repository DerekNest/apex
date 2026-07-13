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
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.SHADOW, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "shadow" in decision.reason


def test_benched_status_blocks_sizing():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.BENCHED, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved


def test_candidate_and_validating_also_block_sizing():
    gate = RiskGate(equity=100_000.0)
    for status in (StrategyStatus.CANDIDATE, StrategyStatus.VALIDATING):
        decision = gate.evaluate_signal(_equity_signal(), status, equity_stats=_stats(), price_y=100.0)
        assert not decision.approved


def test_unregistered_strategy_blocks_sizing():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), None, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "not registered" in decision.reason


def test_live_equity_signal_sizes_successfully():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(hedge_ratio=0.8), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert decision.approved
    assert decision.sizing.shares_x == decision.sizing.shares_y * 0.8
    assert "strategy_status_live" in decision.risk_checks_passed


def test_live_equity_signal_without_stats_rejected():
    gate = RiskGate(equity=100_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, price_y=100.0)
    assert not decision.approved
    assert "stats" in decision.reason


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
    decision = gate.evaluate_signal(_equity_signal(ticker_y="O", ticker_x="AVB"), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "blacklisted" in decision.reason


def test_drawdown_halt_blocks_new_positions():
    gate = RiskGate(equity=100_000.0, dd_soft_limit=0.06, dd_hard_limit=0.12)
    gate.dd_monitor.update(100_000.0)
    gate.equity = 85_000.0  # 15% drawdown, past hard limit
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "drawdown" in decision.reason


def test_correlated_group_cap_blocks_third_pair_on_same_ticker():
    gate = RiskGate(equity=1_000_000.0)
    gate.record_position_opened(["GS", "C"], notional=10_000.0)
    gate.record_position_opened(["GS", "WFC"], notional=10_000.0)

    decision = gate.evaluate_signal(
        _equity_signal(ticker_y="GS", ticker_x="BAC"), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0
    )
    assert not decision.approved
    assert "correlated" in decision.reason.lower() or "GS" in decision.reason


def test_portfolio_max_exposure_blocks_when_near_cap():
    gate = RiskGate(equity=100_000.0, portfolio_max_exposure_pct=0.80)
    gate.record_position_opened(["AAA", "BBB"], notional=79_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert not decision.approved
    assert "exposure" in decision.reason


def test_record_position_closed_frees_exposure_and_correlated_capacity():
    gate = RiskGate(equity=100_000.0, portfolio_max_exposure_pct=0.80)
    gate.record_position_opened(["AAA", "BBB"], notional=79_000.0)
    assert not gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0).approved

    gate.record_position_closed(["AAA", "BBB"], notional=79_000.0)
    decision = gate.evaluate_signal(_equity_signal(), StrategyStatus.LIVE, equity_stats=_stats(), price_y=100.0)
    assert decision.approved
