"""Sync SQLAlchemy engine/session — ported from Wissehr's
backend/app/db/session.py, near-verbatim (pool_pre_ping, pool_size=10,
max_overflow=20).

**The one Wissehr inconsistency deliberately NOT carried forward:**
Wissehr's own `db/session.py` and `core/dependencies.py` each define their
own, slightly different `get_db()` (a pooled `SessionLocal` sessionmaker
here vs. a raw `with Session(engine) as session` there) — noted during
Phase 1 recon (apex-verify-repo-claims-before-porting memory) as a minor
real inconsistency, not a deliberate design. This is the ONE canonical
`get_db()`; `core/dependencies.py` imports it from here rather than
redefining it.

This is a *sync* engine — the only sync one in this codebase; everything
else (ingestion, signal_service, validation, risk_execution) is
async-first. Matches Wissehr's FastAPI-request-scoped session pattern
directly rather than porting it into an async style Wissehr itself
doesn't use, per the mandate's "map onto the existing stack" instruction
for Phase 5 specifically.
"""

from __future__ import annotations

from typing import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from dashboard.app.core.config import settings

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
