import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from validation.models import StrategyRegistrationRow, StrategyStatusHistoryRow, ValidationResultRow


async def test_create_and_read_strategy_registration(session_factory):
    async with session_factory() as session:
        row = StrategyRegistrationRow(strategy_id="statarb", status="candidate")
        session.add(row)
        await session.commit()

    async with session_factory() as session:
        result = await session.execute(
            select(StrategyRegistrationRow).where(StrategyRegistrationRow.strategy_id == "statarb")
        )
        fetched = result.scalar_one()
        assert fetched.status == "candidate"
        assert fetched.consecutive_failures == 0
        assert fetched.demotion_threshold == 3
        assert fetched.promotion_threshold == 5


async def test_validation_result_and_status_history_round_trip(session_factory):
    result_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(StrategyRegistrationRow(strategy_id="cross_market", status="live"))
        session.add(
            ValidationResultRow(
                result_id=result_id,
                strategy_id="cross_market",
                window_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                window_end=datetime(2026, 1, 8, tzinfo=timezone.utc),
                metric_type="brier",
                value=0.19,
                threshold=0.20,
                passed=True,
                consecutive_failures=0,
                resulting_status="live",
            )
        )
        await session.commit()

    async with session_factory() as session:
        session.add(
            StrategyStatusHistoryRow(
                strategy_id="cross_market",
                from_status="validating",
                to_status="live",
                reason="passed walk-forward gate",
                validation_result_id=result_id,
            )
        )
        await session.commit()

    async with session_factory() as session:
        vr = await session.execute(select(ValidationResultRow).where(ValidationResultRow.strategy_id == "cross_market"))
        vr_row = vr.scalar_one()
        assert vr_row.value == 0.19
        assert vr_row.passed is True

        hist = await session.execute(
            select(StrategyStatusHistoryRow).where(StrategyStatusHistoryRow.strategy_id == "cross_market")
        )
        hist_row = hist.scalar_one()
        assert hist_row.validation_result_id == result_id
        assert hist_row.to_status == "live"
