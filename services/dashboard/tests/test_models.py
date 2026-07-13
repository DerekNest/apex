from sqlalchemy import select

from dashboard.app.models import Operator, OperatorRole


async def test_create_and_read_operator(session_factory):
    async with session_factory() as session:
        session.add(Operator(username="derek", hashed_password="hashed", role=OperatorRole.OPERATOR.value))
        await session.commit()

    async with session_factory() as session:
        result = await session.execute(select(Operator).where(Operator.username == "derek"))
        row = result.scalar_one()
        assert row.active is True
        assert row.role == "operator"
