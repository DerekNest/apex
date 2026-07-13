"""Async Postgres engine/session.

SQLAlchemy 2.0 `DeclarativeBase` models, matching Wissehr's style
(backend/app/db/base.py, backend/app/db/session.py) directly — per
ARCHITECTURE.md's Phase 5 plan to map onto that stack rather than
re-deriving folder structure/ORM conventions from scratch. Async here
(asyncpg) rather than Wissehr's sync psycopg2: Validation is a background
service with no request-scoped session lifecycle the way a FastAPI route
has, and the rest of this codebase (ingestion, signal_service) is
async-first — only the *model* style needs to match Wissehr, not the
engine/session machinery around it, since Phase 5's dashboard will open
its own sync session against the same tables independently.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    # ARCHITECTURE.md §2: "All timestamps UTC, ISO-8601" — every
    # Mapped[datetime] column is TIMESTAMP WITH TIME ZONE by default,
    # rather than repeating DateTime(timezone=True) on every column.
    type_annotation_map = {datetime: DateTime(timezone=True)}


def make_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True, pool_size=10, max_overflow=20)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def create_all(engine: AsyncEngine) -> None:
    """Matches Wissehr's `Base.metadata.create_all(bind=engine)` at startup
    — no Alembic / separate migration step, per that repo's own convention
    (a hand-rolled idempotent migration runner, not a full migration
    framework, for a system at this scale)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
