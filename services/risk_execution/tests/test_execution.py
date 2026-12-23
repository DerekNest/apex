from datetime import datetime, timedelta, timezone

import pytest

from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from decimal import Decimal

from risk_execution.execution import ExecutionEngine, ExecutionResult, PolymarketExecutionClient, SubmittedOrderRef
from risk_execution.risk_gate import RiskDecision
from common.kelly_sizing import EquitySizingDecision, BinarySizingDecision

NOW = datetime.now(timezone.utc)


class _FakeAlpacaClient:
    def __init__(self, fail_symbol: str | None = None):
        self.orders_submitted = []
        self._fail_symbol = fail_symbol

    async def submit_order(self, symbol, qty, side, order_type="market", time_in_force="day", limit_price=None):
        self.orders_submitted.append({"symbol": symbol, "qty": qty, "side": side})
        if symbol == self._fail_symbol:
            return None
        return {"id": f"order-{symbol}", "status": "accepted"}


def _equity_signal():
    return Signal(
        signal_id=deterministic_signal_id("statarb", "test"),
        idempotency_key="test",
        strategy_id="statarb",
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[
            SignalLeg(instrument=Instrument(symbol="GS", asset_class="equity", venue="alpaca"), direction=Direction.SHORT),
            SignalLeg(instrument=Instrument(symbol="C", asset_class="equity", venue="alpaca"), direction=Direction.LONG, weight=0.9),
        ],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=2.5),
        horizon=timedelta(days=5),
    )


def _binary_signal():
    return Signal(
        signal_id=deterministic_signal_id("regime_gated_tcn", "test"),
        idempotency_key="test",
        strategy_id="regime_gated_tcn",
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[SignalLeg(instrument=Instrument(symbol="0xabc", asset_class="prediction_market", venue="polymarket"), direction=Direction.LONG)],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.MODEL_PROBABILITY, value=0.6, supporting_metrics={"p_market": 0.45}),
        horizon=timedelta(days=1),
    )


async def test_unapproved_decision_is_not_executed():
    engine = ExecutionEngine(alpaca_client=_FakeAlpacaClient())
    decision = RiskDecision(approved=False, reason="strategy status is shadow")
    result = await engine.execute(_equity_signal(), decision)
    assert result.submitted is False
    assert result.reason == "strategy status is shadow"


async def test_equity_execution_submits_both_legs_and_builds_position():
    fake = _FakeAlpacaClient()
    engine = ExecutionEngine(alpaca_client=fake)
    signal = _equity_signal()
    sizing = EquitySizingDecision(approved=True, notional_y=10_000.0, shares_y=100.0, shares_x=90.0, kelly_fraction=0.1)
    decision = RiskDecision(approved=True, sizing=sizing, risk_checks_passed=["strategy_status_live"])

    result = await engine.execute(signal, decision)

    assert result.submitted is True
    assert len(fake.orders_submitted) == 2
    assert fake.orders_submitted[0] == {"symbol": "GS", "qty": 100.0, "side": "sell"}
    assert fake.orders_submitted[1] == {"symbol": "C", "qty": 90.0, "side": "buy"}

    position = result.position
    assert position.strategy_id == "statarb"
    assert position.legs[0].quantity == -100  # SHORT -> negative signed quantity
    assert position.legs[1].quantity == 90  # LONG -> positive
    assert position.risk_checks_passed == ["strategy_status_live"]
    assert result.submitted_orders == [
        SubmittedOrderRef(symbol="GS", order_id="order-GS"),
        SubmittedOrderRef(symbol="C", order_id="order-C"),
    ]


async def test_equity_execution_reports_partial_when_one_leg_fails():
    # Real live-testing finding, not hypothetical: an earlier version bailed
    # on the first failed leg, silently orphaning whichever leg had already
    # been submitted to Alpaca. Now: the successful leg is still returned
    # and flagged, not dropped.
    fake = _FakeAlpacaClient(fail_symbol="C")
    engine = ExecutionEngine(alpaca_client=fake)
    signal = _equity_signal()
    sizing = EquitySizingDecision(approved=True, notional_y=10_000.0, shares_y=100.0, shares_x=90.0, kelly_fraction=0.1)
    decision = RiskDecision(approved=True, sizing=sizing, risk_checks_passed=[])

    result = await engine.execute(signal, decision)

    assert result.submitted is True
    assert result.partial is True
    assert "PARTIAL" in result.reason
    assert len(result.position.legs) == 1
    assert result.position.legs[0].instrument.symbol == "GS"
    assert result.submitted_orders == [SubmittedOrderRef(symbol="GS", order_id="order-GS")]


async def test_equity_execution_not_submitted_when_every_leg_fails():
    fake = _FakeAlpacaClient(fail_symbol="GS")  # _equity_signal's other leg, C, also fails since qty=90 rounds fine but let's fail both
    engine = ExecutionEngine(alpaca_client=fake)
    signal = _equity_signal()
    sizing = EquitySizingDecision(approved=True, notional_y=10_000.0, shares_y=100.0, shares_x=0.0, kelly_fraction=0.1)
    decision = RiskDecision(approved=True, sizing=sizing, risk_checks_passed=[])

    result = await engine.execute(signal, decision)

    # GS fails outright (fail_symbol); C's sized qty is 0 -> also skipped.
    assert result.submitted is False
    assert result.position is None


async def test_equity_execution_floors_short_leg_quantity_to_whole_shares():
    # Real Alpaca behavior, confirmed live: "fractional orders cannot be
    # sold short" (error 42210000). GS here is SHORT (see _equity_signal).
    fake = _FakeAlpacaClient()
    engine = ExecutionEngine(alpaca_client=fake)
    signal = _equity_signal()
    sizing = EquitySizingDecision(approved=True, notional_y=10_000.0, shares_y=37.804878048, shares_x=34.780488, kelly_fraction=0.1)
    decision = RiskDecision(approved=True, sizing=sizing, risk_checks_passed=[])

    result = await engine.execute(signal, decision)

    assert result.submitted is True
    assert result.partial is False
    assert fake.orders_submitted[0] == {"symbol": "GS", "qty": 37.0, "side": "sell"}  # SHORT -> floored to whole shares
    assert fake.orders_submitted[1] == {"symbol": "C", "qty": 34.780488, "side": "buy"}  # LONG -> fractional untouched
    assert result.position.legs[0].quantity == -37  # signed quantity reflects the floored amount, not the raw sizing output


async def test_prediction_market_execution_never_submits_anywhere():
    engine = ExecutionEngine(alpaca_client=_FakeAlpacaClient())
    signal = _binary_signal()
    sizing = BinarySizingDecision(approved=True, position_size_usd=500.0, kelly_fraction=0.27)
    decision = RiskDecision(approved=True, sizing=sizing, risk_checks_passed=["strategy_status_live"])

    result = await engine.execute(signal, decision)
    assert result.submitted is False
    assert "not implemented" in result.reason


async def test_polymarket_client_raises_not_implemented_directly():
    client = PolymarketExecutionClient()
    with pytest.raises(NotImplementedError):
        await client.submit_order()


async def test_close_position_submits_opposite_side_of_existing_quantities():
    fake = _FakeAlpacaClient()
    engine = ExecutionEngine(alpaca_client=fake)
    # existing position: long 100 GS, short 90 C (mirrors the entry test above)
    legs = [{"symbol": "GS", "quantity": Decimal("100")}, {"symbol": "C", "quantity": Decimal("-90")}]

    result = await engine.close_position(legs)

    assert result.submitted is True
    assert fake.orders_submitted[0] == {"symbol": "GS", "qty": 100.0, "side": "sell"}  # was long -> sell to flatten
    assert fake.orders_submitted[1] == {"symbol": "C", "qty": 90.0, "side": "buy"}  # was short -> buy to flatten
    assert result.submitted_orders == [
        SubmittedOrderRef(symbol="GS", order_id="order-GS"),
        SubmittedOrderRef(symbol="C", order_id="order-C"),
    ]


async def test_close_position_skips_zero_quantity_legs():
    fake = _FakeAlpacaClient()
    engine = ExecutionEngine(alpaca_client=fake)
    legs = [{"symbol": "GS", "quantity": Decimal("0")}, {"symbol": "C", "quantity": Decimal("-90")}]

    result = await engine.close_position(legs)

    assert result.submitted is True
    assert len(fake.orders_submitted) == 1
    assert fake.orders_submitted[0]["symbol"] == "C"


async def test_close_position_attempts_all_legs_even_if_one_fails():
    fake = _FakeAlpacaClient(fail_symbol="GS")
    engine = ExecutionEngine(alpaca_client=fake)
    legs = [{"symbol": "GS", "quantity": Decimal("100")}, {"symbol": "C", "quantity": Decimal("-90")}]

    result = await engine.close_position(legs)

    # unlike _execute_equity, a failed leg does not stop the other leg
    # from being attempted — see close_position's docstring
    assert len(fake.orders_submitted) == 2
    assert result.submitted is True  # C's leg still went through
    assert result.submitted_orders == [SubmittedOrderRef(symbol="C", order_id="order-C")]


async def test_close_position_reports_not_submitted_if_every_leg_fails():
    fake = _FakeAlpacaClient(fail_symbol="GS")
    engine = ExecutionEngine(alpaca_client=fake)
    legs = [{"symbol": "GS", "quantity": Decimal("100")}]

    result = await engine.close_position(legs)

    assert result.submitted is False
    assert result.submitted_orders == []


async def test_no_order_is_sent_when_one_leg_rounds_to_zero_shares():
    fake = _FakeAlpacaClient()
    sizing = EquitySizingDecision(approved=True, notional_y=1_000.0, shares_y=0.95, shares_x=6.5)  # GS is short
    result = await ExecutionEngine(alpaca_client=fake).execute(_equity_signal(), RiskDecision(approved=True, sizing=sizing))
    assert result.submitted is False
    assert fake.orders_submitted == []
