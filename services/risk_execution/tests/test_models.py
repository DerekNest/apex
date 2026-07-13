import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from risk_execution.models import FillRow, PositionRow, RiskLimitRow


async def test_position_round_trip_with_json_legs(session_factory):
    position_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            PositionRow(
                position_id=position_id,
                strategy_id="statarb",
                linked_signal_ids=[str(uuid.uuid4())],
                legs=[
                    {"symbol": "GS", "asset_class": "equity", "venue": "alpaca", "quantity": "10", "entry_price": "450.00"},
                    {"symbol": "C", "asset_class": "equity", "venue": "alpaca", "quantity": "-15", "entry_price": "60.00"},
                ],
                status="open",
                opened_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                sizing_method="kelly_fraction_vol_scaled",
                risk_checks_passed=["portfolio_max_exposure", "correlated_group_GS"],
            )
        )
        await session.commit()

    async with session_factory() as session:
        result = await session.execute(select(PositionRow).where(PositionRow.position_id == position_id))
        row = result.scalar_one()
        assert row.status == "open"
        assert len(row.legs) == 2
        assert row.legs[0]["symbol"] == "GS"
        assert row.realized_pnl == Decimal("0")


async def test_fill_references_position(session_factory):
    position_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            PositionRow(
                position_id=position_id,
                strategy_id="regime_gated_tcn",
                linked_signal_ids=[],
                legs=[],
                status="open",
                opened_at=datetime.now(timezone.utc),
                sizing_method="binary_kelly",
                risk_checks_passed=[],
            )
        )
        await session.commit()

    async with session_factory() as session:
        session.add(
            FillRow(
                broker_order_id="order-0xabc-1",
                position_id=position_id,
                symbol="0xabc",
                venue="polymarket",
                quantity=Decimal("100"),
                price=Decimal("0.45"),
                fee=Decimal("0.50"),
            )
        )
        await session.commit()

    async with session_factory() as session:
        result = await session.execute(select(FillRow).where(FillRow.position_id == position_id))
        fill = result.scalar_one()
        assert fill.price == Decimal("0.45")


async def test_risk_limit_upsert_and_utilization_update(session_factory):
    async with session_factory() as session:
        session.add(
            RiskLimitRow(
                limit_id="portfolio_max_exposure",
                scope="portfolio",
                scope_key="portfolio",
                limit_type="max_exposure",
                threshold=Decimal("0.80"),
                current_utilization=Decimal("0.10"),
                breach_action="block",
            )
        )
        await session.commit()

    async with session_factory() as session:
        row = await session.get(RiskLimitRow, "portfolio_max_exposure")
        row.current_utilization = Decimal("0.45")
        await session.commit()

    async with session_factory() as session:
        row = await session.get(RiskLimitRow, "portfolio_max_exposure")
        assert row.current_utilization == Decimal("0.45")
