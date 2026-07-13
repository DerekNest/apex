from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from risk_execution.models import SignalRow
from risk_execution.signal_store import record_signal


def _signal(strategy_id="statarb", discriminator="test"):
    return Signal(
        signal_id=deterministic_signal_id(strategy_id, discriminator),
        idempotency_key=discriminator,
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        generated_at=datetime.now(timezone.utc),
        legs=[SignalLeg(instrument=Instrument(symbol="GS", asset_class="equity", venue="alpaca"), direction=Direction.LONG)],
        confidence=0.7,
        statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=2.5),
        horizon=timedelta(days=5),
    )


async def test_record_signal_persists_and_returns_true(session_factory):
    signal = _signal()
    async with session_factory() as session:
        created = await record_signal(session, signal)
    assert created is True

    async with session_factory() as session:
        result = await session.execute(select(SignalRow).where(SignalRow.signal_id == signal.signal_id))
        row = result.scalar_one()
        assert row.strategy_id == "statarb"
        assert row.horizon_seconds == timedelta(days=5).total_seconds()


async def test_duplicate_signal_id_is_idempotent(session_factory):
    signal = _signal()
    async with session_factory() as session:
        first = await record_signal(session, signal)
    async with session_factory() as session:
        second = await record_signal(session, signal)  # same signal_id — simulates bus redelivery

    assert first is True
    assert second is False

    async with session_factory() as session:
        result = await session.execute(select(SignalRow).where(SignalRow.strategy_id == "statarb"))
        rows = result.scalars().all()
        assert len(rows) == 1  # no duplicate row despite two insert attempts


async def test_different_signals_both_persist(session_factory):
    async with session_factory() as session:
        created1 = await record_signal(session, _signal(discriminator="a"))
        created2 = await record_signal(session, _signal(discriminator="b"))
    assert created1 is True
    assert created2 is True
