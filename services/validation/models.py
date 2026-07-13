"""Postgres tables for the strategy registry — ARCHITECTURE.md §3:

"`strategy_registry` + `strategy_status_history` (every transition, with
the `ValidationResult` that caused it)" and "`validation_results` (full
history, not just latest)."

SQLAlchemy 2.0 `Mapped`/`mapped_column` style, matching the version
Wissehr's requirements.txt pins (sqlalchemy==2.0.30) — same ORM idiom,
even though the engine underneath is async here (see common/db.py).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from common.db import Base


class StrategyRegistrationRow(Base):
    """Current state — the one row per strategy that Risk/Execution reads
    (ARCHITECTURE.md §1.4: "Checks the emitting strategy's current
    StrategyStatus from Postgres/Redis — not trusting a flag on the signal
    itself"). One writer (Validation), many readers."""

    __tablename__ = "strategy_registry"

    strategy_id: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(default="candidate")
    consecutive_failures: Mapped[int] = mapped_column(default=0)
    consecutive_passes: Mapped[int] = mapped_column(default=0)
    demotion_threshold: Mapped[int] = mapped_column(default=3)
    promotion_threshold: Mapped[int] = mapped_column(default=5)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ValidationResultRow(Base):
    """Full history of every walk-forward / decay-monitor score ever
    computed — never overwritten, only appended to."""

    __tablename__ = "validation_results"

    result_id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    strategy_id: Mapped[str] = mapped_column(ForeignKey("strategy_registry.strategy_id"))
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    metric_type: Mapped[str]
    value: Mapped[float]
    threshold: Mapped[float]
    passed: Mapped[bool]
    consecutive_failures: Mapped[int]
    resulting_status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class StrategyStatusHistoryRow(Base):
    """Every status transition, with the ValidationResult that caused it
    — the audit trail ARCHITECTURE.md's "reconstruct six months later"
    requirement is for."""

    __tablename__ = "strategy_status_history"
    __table_args__ = (UniqueConstraint("strategy_id", "transitioned_at", "to_status", name="uq_status_history_event"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(ForeignKey("strategy_registry.strategy_id"))
    from_status: Mapped[str]
    to_status: Mapped[str]
    reason: Mapped[str]
    validation_result_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("validation_results.result_id"))
    transitioned_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DailyBarRow(Base):
    """Historical daily OHLC bars — Phase 6. Owned by `validation` (the
    consumer, via bars_loader.py + statarb_fold_backtest.py) even though
    `ingestion/equities/backfill.py` is what populates it, matching this
    repo's existing producer/consumer split (risk_execution owns SignalRow
    though signal_service produces the data; validation owns
    StrategyRegistrationRow the same way).

    `adjustment` is recorded per row rather than assumed globally so a
    future pull with different adjustment settings can't silently mix with
    this data — see backfill.py's docstring on why `adjustment="all"`
    (split+dividend) was chosen for the initial backfill.
    """

    __tablename__ = "daily_bars"

    symbol: Mapped[str] = mapped_column(primary_key=True)
    bar_date: Mapped[date] = mapped_column(primary_key=True)
    open: Mapped[float]
    high: Mapped[float]
    low: Mapped[float]
    close: Mapped[float]
    volume: Mapped[float]
    adjustment: Mapped[str]
    fetched_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
