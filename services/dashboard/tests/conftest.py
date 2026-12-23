import os

import pytest

from common.db import create_all, make_engine, make_session_factory
from dashboard.app.models import Operator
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
    # Dashboard's data-route tests read across every other service's
    # tables (it's a read-only aggregator), so its fixture cleans up all
    # of them, not just its own Operator table.
    async with factory() as session:
        await session.execute(Operator.__table__.delete())
        await session.execute(FillRow.__table__.delete())
        await session.execute(OrderRow.__table__.delete())
        await session.execute(PositionRow.__table__.delete())
        await session.execute(SignalRow.__table__.delete())
        await session.execute(RiskLimitRow.__table__.delete())
        await session.execute(StrategyStatusHistoryRow.__table__.delete())
        await session.execute(ValidationResultRow.__table__.delete())
        await session.execute(StrategyRegistrationRow.__table__.delete())
        await session.commit()
    await engine.dispose()

# These modules need Postgres outside the fixture above (dashboard.main connects at import
# time), so a fixture-level skip comes too late: collection itself would fail
# and abort the whole run.
collect_ignore = ["test_auth.py", "test_data_routes.py", "test_rbac.py"] if os.environ.get("SKIP_PG_TESTS") == "1" else []
