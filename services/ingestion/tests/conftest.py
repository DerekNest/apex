import os

import pytest

from common.db import create_all, make_engine, make_session_factory
from validation.models import DailyBarRow

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://apex:apex_dev@localhost:55432/apex")


@pytest.fixture
async def session_factory():
    if os.environ.get("SKIP_PG_TESTS") == "1":
        pytest.skip("dockerized Postgres not available")
    engine = make_engine(DATABASE_URL)
    await create_all(engine)
    factory = make_session_factory(engine)
    yield factory
    async with factory() as session:
        await session.execute(DailyBarRow.__table__.delete())
        await session.commit()
    await engine.dispose()
