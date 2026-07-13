"""Postgres tables for Risk & Execution — ARCHITECTURE.md §3:
"`positions`, `fills`", "`risk_limits` (config + utilization snapshots)",
and "`signals` (append-only; every emitted signal, including shadow-mode
ones)."

`SignalRow` was speced in §3 back in Phase 0 but never actually built —
Phase 2 built the `Signal` pydantic contract and Phase 4 built the
Postgres-backed Position/RiskLimit tables, but nothing had yet built the
durable signals log itself, or the ON CONFLICT (signal_id) DO NOTHING
insert path §2.1 names as the load-bearing idempotency enforcement for
bus redelivery. Filled in now, at the start of Phase 5, because the
dashboard's signal feed is the first thing that actually needs to read it
— see signal_store.py for the insert path.

SQLAlchemy 2.0 `Mapped`/`mapped_column` style, matching validation/models.py
and (through it) Wissehr's ORM idiom.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from common.db import Base


class SignalRow(Base):
    __tablename__ = "signals"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_signals_idempotency_key"),)

    signal_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str]
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    strategy_id: Mapped[str]
    strategy_version: Mapped[str]
    generated_at: Mapped[datetime]
    legs: Mapped[list] = mapped_column(JSON)  # list[SignalLeg]-shaped dicts
    confidence: Mapped[float]
    statistical_basis: Mapped[dict] = mapped_column(JSON)  # StatisticalBasis-shaped dict
    horizon_seconds: Mapped[float]  # Signal.horizon (a timedelta) stored as seconds
    regime_context: Mapped[str | None] = mapped_column(default=None)
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())  # when Risk/Execution durably logged it


class PositionRow(Base):
    __tablename__ = "positions"

    position_id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    strategy_id: Mapped[str]
    linked_signal_ids: Mapped[list] = mapped_column(JSON)  # list[str] (UUIDs as strings)
    legs: Mapped[list] = mapped_column(JSON)  # list[PositionLeg]-shaped dicts
    status: Mapped[str]
    opened_at: Mapped[datetime]
    closed_at: Mapped[datetime | None] = mapped_column(default=None)
    realized_pnl: Mapped[Decimal] = mapped_column(default=Decimal("0"))
    unrealized_pnl: Mapped[Decimal] = mapped_column(default=Decimal("0"))
    sizing_method: Mapped[str]
    risk_checks_passed: Mapped[list] = mapped_column(JSON)  # list[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class FillRow(Base):
    __tablename__ = "fills"
    # Phase 7: keyed on Alpaca's own order id, not just the generated
    # fill_id PK — a poll that observes the same filled order twice (e.g.
    # after a process restart re-scans pending OrderRows) must not create
    # a second fill, per the same natural-key idempotency pattern as
    # SignalRow.idempotency_key / daily_bars' (symbol, bar_date). One
    # FillRow per Alpaca order's *terminal* state (REST polling sees the
    # final filled_qty/filled_avg_price, not a stream of individual
    # partial-fill events the way the trade-updates WebSocket would) —
    # see fills_poller.py's module docstring for why REST polling was
    # chosen over that stream for this codebase.
    __table_args__ = (UniqueConstraint("broker_order_id", name="uq_fills_broker_order_id"),)

    fill_id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    broker_order_id: Mapped[str]
    position_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("positions.position_id"))
    symbol: Mapped[str]
    venue: Mapped[str]
    quantity: Mapped[Decimal]  # signed
    price: Mapped[Decimal]
    fee: Mapped[Decimal] = mapped_column(default=Decimal("0"))
    filled_at: Mapped[datetime] = mapped_column(server_default=func.now())


class OrderRow(Base):
    """Tracks every order this system has submitted to Alpaca, linking it
    back to the Position/leg it belongs to — the join key fills_poller.py
    needs to map a polled order's terminal state back to "which position
    does this update," since Alpaca's order response carries no notion of
    our internal Position at all. `intent` distinguishes an entry order
    (updates PositionLeg.entry_price on fill) from a close order (realizes
    PnL and closes the Position once every leg's close order has filled)."""

    __tablename__ = "orders"

    order_id: Mapped[str] = mapped_column(primary_key=True)  # Alpaca's own order id
    position_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("positions.position_id"))
    symbol: Mapped[str]
    intent: Mapped[str]  # "open" | "close"
    submitted_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # NULL = fills_poller.py still watching it. Set once the order reaches
    # ANY terminal Alpaca status — "filled" (a FillRow also gets written)
    # or a dead status like "canceled"/"rejected"/"expired" (no FillRow,
    # but polling it forever would be pointless and unbounded).
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)


class RiskLimitRow(Base):
    __tablename__ = "risk_limits"

    limit_id: Mapped[str] = mapped_column(primary_key=True)
    scope: Mapped[str]
    scope_key: Mapped[str]
    limit_type: Mapped[str]
    threshold: Mapped[Decimal]
    current_utilization: Mapped[Decimal] = mapped_column(default=Decimal("0"))
    breach_action: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
