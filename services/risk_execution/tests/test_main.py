import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import fakeredis
import pytest
from sqlalchemy import select

from common import position_state
from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from common.execution_contracts import Position, PositionLeg, PositionStatus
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
from risk_execution.execution import ExecutionEngine, ExecutionResult, SubmittedOrderRef
from risk_execution.main import _feed_price_cache, _handle_signal, _restore_equity, _restore_open_positions
from risk_execution.models import OrderRow, PositionRow, SignalRow
from risk_execution.risk_gate import RiskGate
from risk_execution.correlated_groups import build_correlated_group_limits
from validation.registry import StrategyRegistry

NOW = datetime.now(timezone.utc)


def _binary_signal(strategy_id="regime_gated_tcn", discriminator="test1", p_model=0.6, p_market=0.45):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, discriminator),
        idempotency_key=discriminator,
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[SignalLeg(instrument=Instrument(symbol="0xabc", asset_class="prediction_market", venue="polymarket"), direction=Direction.LONG)],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.MODEL_PROBABILITY, value=p_model, supporting_metrics={"p_market": p_market}),
        horizon=timedelta(days=1),
    )


def _equity_signal(strategy_id="statarb", discriminator="test2"):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, discriminator),
        idempotency_key=discriminator,
        strategy_id=strategy_id,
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


def _close_signal(strategy_id="statarb", discriminator="close-test"):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, discriminator),
        idempotency_key=discriminator,
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        generated_at=NOW,
        legs=[
            SignalLeg(instrument=Instrument(symbol="GS", asset_class="equity", venue="alpaca"), direction=Direction.FLAT),
            SignalLeg(instrument=Instrument(symbol="C", asset_class="equity", venue="alpaca"), direction=Direction.FLAT),
        ],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=0.1),
        horizon=timedelta(days=5),
    )


async def _insert_open_position(session_factory, strategy_id="statarb", position_id=None):
    position_id = position_id or uuid4()
    async with session_factory() as session:
        session.add(
            PositionRow(
                position_id=position_id,
                strategy_id=strategy_id,
                linked_signal_ids=[],
                legs=[
                    {"instrument": {"symbol": "GS", "asset_class": "equity", "venue": "alpaca"}, "quantity": "100", "entry_price": "450.00", "current_price": None},
                    {"instrument": {"symbol": "C", "asset_class": "equity", "venue": "alpaca"}, "quantity": "-90", "entry_price": "60.00", "current_price": None},
                ],
                status="open",
                opened_at=NOW,
                sizing_method="kelly_fraction_vol_scaled",
                risk_checks_passed=[],
            )
        )
        await session.commit()
    return position_id


class _RecordsCloseOrders:
    async def execute(self, signal, decision):
        raise AssertionError("close signals must not reach RiskGate/execute() — only close_position()")

    async def close_position(self, legs):
        return ExecutionResult(
            submitted=True,
            submitted_orders=[SubmittedOrderRef(symbol=leg["symbol"], order_id=f"close-{leg['symbol']}") for leg in legs],
        )


class _NeverExecutes:
    async def execute(self, signal, decision):
        return ExecutionResult(submitted=False, reason="not implemented")


class _AlwaysExecutes:
    """Forces submitted=True regardless of asset class — the real
    ExecutionEngine can't reach this today (prediction-market execution
    isn't implemented, equity sizing always lacks trailing stats), but the
    persistence code path downstream of "an order was actually submitted"
    still needs to be proven correct on its own.

    `submitted_orders` is populated deliberately, not left at its default
    empty list — an earlier version of this fake left it empty, which
    meant `_handle_signal`'s OrderRow-persistence loop never actually ran
    under test. A real FK-ordering bug (positions vs. orders insert order
    — see main.py's comment on the `session.flush()` this masked) only
    surfaced against the real ExecutionEngine in a live run, invisible to
    the whole test suite until this fake was fixed to match reality."""

    async def execute(self, signal, decision):
        leg = signal.legs[0]
        position = Position(
            position_id=uuid4(),
            strategy_id=signal.strategy_id,
            linked_signal_ids=[signal.signal_id],
            legs=[PositionLeg(instrument=leg.instrument, quantity="10", entry_price="100.00")],
            status=PositionStatus.OPEN,
            opened_at=datetime.now(timezone.utc),
            sizing_method="test",
            risk_checks_passed=decision.risk_checks_passed,
        )
        return ExecutionResult(
            submitted=True, position=position, submitted_orders=[SubmittedOrderRef(symbol=leg.instrument.symbol, order_id="order-test-1")]
        )


async def test_feed_price_cache_updates_on_equity_quotes_only(session_factory):
    cache: dict[str, float] = {}
    equity_event = MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="test",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol="GS",
        observed_at=NOW,
        payload={"bid": 100.0, "ask": 100.2, "bid_size": 1, "ask_size": 1},
    )
    await _feed_price_cache(cache, "0-1", equity_event.model_dump(mode="json"))
    assert cache["GS"] == 100.1

    pm_event = MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
        source="test",
        asset_class=AssetClass.PREDICTION_MARKET,
        venue=Venue.POLYMARKET,
        symbol="0xabc",
        observed_at=NOW,
        payload={"question": "q", "yes_price": 0.5, "expiry_ts": 0.0, "volume_24h": 0.0},
    )
    await _feed_price_cache(cache, "0-2", pm_event.model_dump(mode="json"))
    assert "0xabc" not in cache


async def test_handle_signal_records_signal_even_when_unregistered(session_factory):
    registry = StrategyRegistry(session_factory)
    risk_gate = RiskGate(equity=100_000.0)
    engine = _NeverExecutes()
    signal = _binary_signal(strategy_id="unregistered_strategy")

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(SignalRow).where(SignalRow.signal_id == signal.signal_id))
        assert result.scalar_one() is not None


async def test_handle_signal_rejects_when_not_live(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("regime_gated_tcn")  # starts CANDIDATE, not LIVE
    risk_gate = RiskGate(equity=100_000.0)
    engine = _AlwaysExecutes()
    signal = _binary_signal()

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(PositionRow).where(PositionRow.strategy_id == "regime_gated_tcn"))
        assert result.first() is None  # CANDIDATE status blocked sizing, so execute() was never reached


async def test_handle_signal_live_binary_signal_persists_position_when_execution_succeeds(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("regime_gated_tcn")
    await registry.record_validation_result(
        "regime_gated_tcn", NOW - timedelta(days=1), NOW, "brier", 0.1, 0.2
    )  # passes -> promotes CANDIDATE straight to LIVE
    assert await registry.get_status("regime_gated_tcn") == StrategyStatus.LIVE

    risk_gate = RiskGate(equity=100_000.0)
    engine = _AlwaysExecutes()
    signal = _binary_signal(p_model=0.6, p_market=0.45)

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(PositionRow).where(PositionRow.strategy_id == "regime_gated_tcn"))
        row = result.scalar_one()
        assert row.status == "open"
    assert risk_gate.current_exposure > 0


async def test_handle_signal_live_equity_signal_rejected_without_hedge_leg_price(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    await registry.record_validation_result("statarb", NOW - timedelta(days=1), NOW, "sharpe", 1.2, 0.5)
    assert await registry.get_status("statarb") == StrategyStatus.LIVE

    risk_gate = RiskGate(equity=100_000.0)
    engine = _AlwaysExecutes()
    signal = _equity_signal()

    await _handle_signal(session_factory, registry, risk_gate, engine, {"GS": 450.0}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(PositionRow).where(PositionRow.strategy_id == "statarb"))
        assert result.first() is None  # no price for C -> can't size the hedge leg -> rejected before execution


async def test_handle_signal_first_trade_on_a_pair_opens_and_is_reported_to_the_strategy(session_factory):
    """No trailing stats yet (the pair has never traded): the signal is
    bootstrap-sized rather than rejected, and the open position is
    recorded where the strategy can see it."""
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    await registry.record_validation_result("statarb", NOW - timedelta(days=1), NOW, "sharpe", 1.2, 0.5)

    risk_gate = RiskGate(equity=100_000.0)
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    signal = _equity_signal()

    await _handle_signal(
        session_factory, registry, risk_gate, _AlwaysExecutes(), {"GS": 450.0, "C": 60.0}, [], "0-1", signal.model_dump(mode="json"),
        position_state_redis=redis_client,
    )

    async with session_factory() as session:
        result = await session.execute(select(PositionRow).where(PositionRow.strategy_id == "statarb"))
        assert result.scalar_one().status == "open"
    # The fake engine only opens the GS leg: 1% of $100k, rounded down to 2
    # whole shares at $450. The C leg was never submitted, so it isn't counted.
    assert risk_gate.current_exposure == pytest.approx(900.0)

    state = json.loads(await redis_client.get(position_state._key("statarb", "GS/C")))
    assert state["hedge_ratio"] == 0.9
    assert state["direction"] == -1  # the signal shorts GS (the Y leg)

    await position_state.record_closed(redis_client, "statarb", "GS/C")
    assert await redis_client.get(position_state._key("statarb", "GS/C")) is None


async def test_handle_signal_duplicate_is_a_no_op(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("regime_gated_tcn")
    await registry.record_validation_result("regime_gated_tcn", NOW - timedelta(days=1), NOW, "brier", 0.1, 0.2)

    risk_gate = RiskGate(equity=100_000.0)
    engine = _AlwaysExecutes()
    signal = _binary_signal(discriminator="dup-test")
    data = signal.model_dump(mode="json")

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", data)
    exposure_after_first = risk_gate.current_exposure

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-2", data)
    assert risk_gate.current_exposure == exposure_after_first  # second delivery was a no-op, not sized again


async def test_close_signal_is_a_no_op_when_no_matching_open_position(session_factory):
    registry = StrategyRegistry(session_factory)
    risk_gate = RiskGate(equity=100_000.0)
    engine = _RecordsCloseOrders()
    signal = _close_signal()

    # must not raise (close_position would raise AssertionError if reached
    # incorrectly via execute()) and must not create any OrderRow
    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(OrderRow))
        assert result.first() is None


async def test_close_signal_routes_around_risk_gate_and_submits_close_orders(session_factory):
    position_id = await _insert_open_position(session_factory)
    registry = StrategyRegistry(session_factory)
    risk_gate = RiskGate(equity=100_000.0)
    engine = _RecordsCloseOrders()
    signal = _close_signal()

    # not registered with Validation at all — proves close routing happens
    # BEFORE the strategy-status check, unlike entry signals, since
    # flattening an existing position isn't "new sizing" gated on LIVE
    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", signal.model_dump(mode="json"))

    async with session_factory() as session:
        result = await session.execute(select(OrderRow).where(OrderRow.position_id == position_id))
        orders = result.scalars().all()
    assert {o.symbol for o in orders} == {"GS", "C"}
    assert all(o.intent == "close" for o in orders)

    # position itself is untouched until fills_poller observes the fills
    async with session_factory() as session:
        row = await session.get(PositionRow, position_id)
        assert row.status == "open"


async def test_close_signal_duplicate_delivery_is_a_no_op(session_factory):
    position_id = await _insert_open_position(session_factory)
    registry = StrategyRegistry(session_factory)
    risk_gate = RiskGate(equity=100_000.0)
    engine = _RecordsCloseOrders()
    signal = _close_signal()
    data = signal.model_dump(mode="json")

    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-1", data)
    await _handle_signal(session_factory, registry, risk_gate, engine, {}, [], "0-2", data)

    async with session_factory() as session:
        result = await session.execute(select(OrderRow).where(OrderRow.position_id == position_id))
        orders = result.scalars().all()
    assert len(orders) == 2  # not 4 — second delivery was a no-op


class _FakeAlpaca:
    def __init__(self):
        self.orders = []

    async def submit_order(self, symbol, qty, side, **kwargs):
        self.orders.append((symbol, qty, side))
        return {"id": f"order-{len(self.orders)}"}


async def _live_statarb(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    await registry.record_validation_result("statarb", NOW - timedelta(days=1), NOW, "sharpe", 1.2, 0.5)
    return registry


async def test_first_trade_through_the_real_engine_is_hedged_and_counts_both_legs(session_factory):
    registry = await _live_statarb(session_factory)
    risk_gate = RiskGate(equity=100_000.0)
    alpaca = _FakeAlpaca()
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    args = (session_factory, registry, risk_gate, ExecutionEngine(alpaca), {"GS": 450.0, "C": 60.0}, [])

    await _handle_signal(*args, "0-1", _equity_signal().model_dump(mode="json"), position_state_redis=redis_client)

    assert alpaca.orders == [("GS", 2.0, "sell"), ("C", pytest.approx(13.5), "buy")]  # $900 short, 0.9 x $900 long
    assert risk_gate.current_exposure == pytest.approx(900.0 + 810.0)

    # A second entry on the pair while it is open must not stack, even
    # though it is a new signal and Redis is not consulted here.
    again = _equity_signal(discriminator="next-day").model_dump(mode="json")
    await _handle_signal(*args, "0-2", again, position_state_redis=redis_client)
    assert len(alpaca.orders) == 2


async def test_restart_restores_exposure_and_position_state_from_postgres(session_factory):
    registry = await _live_statarb(session_factory)
    signal = _equity_signal()
    await _handle_signal(
        session_factory, registry, RiskGate(equity=100_000.0), ExecutionEngine(_FakeAlpaca()), {"GS": 450.0, "C": 60.0}, [], "0-1",
        signal.model_dump(mode="json"),
    )
    async with session_factory() as session:  # as fills_poller does once the entry fills
        row = (await session.execute(select(PositionRow))).scalar_one()
        row.legs = [{**leg, "entry_price": price} for leg, price in zip(row.legs, ("451.00", "60.00"))]
        await session.commit()

    fresh_gate = RiskGate(equity=100_000.0)
    empty_redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    assert await _restore_open_positions(session_factory, fresh_gate, empty_redis) == 1

    assert fresh_gate.current_exposure == pytest.approx(2 * 451.0 + 13.5 * 60.0)
    assert fresh_gate.correlated_tracker.current_utilization("GS") == 1
    state = json.loads(await empty_redis.get(position_state._key("statarb", "GS/C")))
    assert (state["direction"], state["hedge_ratio"]) == (-1, 0.9)


async def test_restart_restores_equity_and_a_drawdown_halt_from_postgres(session_factory):
    async with session_factory() as session:
        # A gain, a 13% fall from the peak (past the 12% limit), and a
        # recovery that is too small to lift the halt. Saved out of order.
        for day, pnl in ((3, 4_000), (1, 10_000), (2, -14_300)):
            closed_at = NOW + timedelta(days=day)
            session.add(
                PositionRow(
                    position_id=uuid4(), strategy_id="statarb", linked_signal_ids=[], legs=[], status="closed",
                    opened_at=NOW, closed_at=closed_at, realized_pnl=pnl, sizing_method="test", risk_checks_passed=[],
                )
            )
        await session.commit()

    gate = RiskGate(equity=100_000.0, dd_soft_limit=0.06, dd_hard_limit=0.12)
    await _restore_equity(session_factory, gate)

    assert gate.equity == 99_700.0
    assert gate.dd_monitor.peak_equity == 110_000.0
    assert gate.dd_monitor.halted
