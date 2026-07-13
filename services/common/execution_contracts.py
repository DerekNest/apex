"""`Position` and `RiskLimit` — ARCHITECTURE.md §2.2/§2.3, field-for-field.
Deferred until Phase 4 in §2's own words ("nothing before Phase 4 needs
them") — this is Phase 4, so they're now real.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, Field

from common.signal_contracts import Instrument


class PositionStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    REDUCE_ONLY = "reduce_only"  # forced by a risk breach or feed outage —
    # new entries blocked, exits still allowed


class PositionLeg(BaseModel):
    instrument: Instrument
    quantity: Decimal  # signed: + long, - short
    entry_price: Decimal
    current_price: Decimal | None = None


class Position(BaseModel):
    position_id: UUID
    strategy_id: str  # attribution only — sizing was Risk's call
    linked_signal_ids: list[UUID]
    legs: list[PositionLeg]
    status: PositionStatus
    opened_at: datetime
    closed_at: datetime | None = None
    realized_pnl: Decimal = Decimal("0")
    unrealized_pnl: Decimal = Decimal("0")
    sizing_method: str  # e.g. "kelly_fraction_vol_scaled", "binary_kelly"
    risk_checks_passed: list[str]  # which RiskLimit ids were evaluated, for audit reconstruction


class RiskScope(str, Enum):
    STRATEGY = "strategy"
    INSTRUMENT = "instrument"
    CORRELATED_GROUP = "correlated_group"  # e.g. same underlying across a
    # stat-arb pair AND a cross-market signal
    PORTFOLIO = "portfolio"


class RiskLimitType(str, Enum):
    MAX_EXPOSURE = "max_exposure"
    MAX_DRAWDOWN = "max_drawdown"
    MAX_CORRELATED_EXPOSURE = "max_correlated_exposure"
    KELLY_CAP = "kelly_cap"


class BreachAction(str, Enum):
    BLOCK = "block"  # reject the new position entirely
    REDUCE = "reduce_only"  # existing positions in scope go reduce-only
    ALERT_ONLY = "alert_only"


class RiskLimit(BaseModel):
    limit_id: str
    scope: RiskScope
    scope_key: str  # strategy_id, symbol, correlated_group_id, or "portfolio"
    limit_type: RiskLimitType
    threshold: Decimal
    current_utilization: Decimal = Decimal("0")
    breach_action: BreachAction
