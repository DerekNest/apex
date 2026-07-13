import os

import pytest

from common.db import create_all, make_engine, make_session_factory
from risk_execution.models import FillRow, OrderRow, PositionRow, RiskLimitRow, SignalRow
from validation.models import StrategyRegistrationRow, StrategyStatusHistoryRow, ValidationResultRow

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://apex:apex_dev@localhost:55432/apex")


@pytest.fixture
async def session_factory():
    if os.environ.get("SKIP_PG_TESTS") == "1":
        pytest.skip("dockerized Postgres not available")
    engine = make_engine(DATABASE_URL)
    await create_all(engine)
    factory = make_session_factory(engine)
    yield factory
    # risk_execution/tests/test_main.py exercises the full signal ->
    # StrategyRegistry -> RiskGate pipeline, which writes to validation's
    # tables too (not just this service's own) — clean up both, same
    # lesson as the earlier "statarb" collision documented in
    # services/README.md.
    async with factory() as session:
        await session.execute(FillRow.__table__.delete())
        await session.execute(OrderRow.__table__.delete())
        await session.execute(PositionRow.__table__.delete())
        await session.execute(RiskLimitRow.__table__.delete())
        await session.execute(SignalRow.__table__.delete())
        await session.execute(StrategyStatusHistoryRow.__table__.delete())
        await session.execute(ValidationResultRow.__table__.delete())
        await session.execute(StrategyRegistrationRow.__table__.delete())
        await session.commit()
    await engine.dispose()
