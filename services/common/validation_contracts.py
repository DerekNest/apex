"""`StrategyRegistration` / `ValidationResult` — ARCHITECTURE.md §2.4,
field-for-field. Named there because Risk and Signal both depend on their
existence even though full validation logic was Phase 3 — this is Phase 3,
so these are now real.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class StrategyStatus(str, Enum):
    CANDIDATE = "candidate"  # registered, not yet validated
    VALIDATING = "validating"  # walk-forward run in progress
    LIVE = "live"  # passing gate, signals sized
    SHADOW = "shadow"  # signals generated + logged, not sized
    BENCHED = "benched"  # signal generation itself paused


MetricType = Literal["sharpe", "brier", "accuracy"]


class ValidationResult(BaseModel):
    result_id: UUID
    strategy_id: str
    window_start: datetime
    window_end: datetime
    metric_type: MetricType
    value: float
    threshold: float
    passed: bool
    consecutive_failures: int
    resulting_status: StrategyStatus
