import os

import pytest

from common.db import create_all, make_engine, make_session_factory
from validation.models import DailyBarRow, StrategyRegistrationRow, StrategyStatusHistoryRow, ValidationResultRow

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://apex:apex_dev@localhost:55432/apex")


@pytest.fixture
async def session_factory():
    # Centralized here rather than a pytestmark in each test file that
    # uses this fixture — a file that touches Postgres but forgets the
    # marker would fail with a raw connection error instead of skipping
    # cleanly when no dockerized Postgres is available (e.g. CI without
    # the container, or a contributor without Docker running).
    if os.environ.get("SKIP_PG_TESTS") == "1":
        pytest.skip("dockerized Postgres not available")
    engine = make_engine(DATABASE_URL)
    await create_all(engine)
    factory = make_session_factory(engine)
    yield factory
    async with factory() as session:
        await session.execute(StrategyStatusHistoryRow.__table__.delete())
        await session.execute(ValidationResultRow.__table__.delete())
        await session.execute(StrategyRegistrationRow.__table__.delete())
        await session.execute(DailyBarRow.__table__.delete())
        await session.commit()
    await engine.dispose()
