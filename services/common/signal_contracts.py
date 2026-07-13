"""The `Signal` contract from ARCHITECTURE.md §2.1, field-for-field.

`Position` and `RiskLimit` (§2.2/§2.3) aren't defined here yet — nothing
before Phase 4 (Risk & Execution) needs them, so building them now would be
designing ahead of what any code actually calls, which the doc's own §7
non-goals explicitly defers. `StrategyStatus`/`ValidationResult` (§2.4)
are Phase 3's (Validation) to define for the same reason — Phase 2 code
only ever reads a `StrategyStatus` string, never constructs the full
registration record.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import Literal
from uuid import UUID, uuid5, NAMESPACE_URL

from pydantic import BaseModel, Field


class Instrument(BaseModel):
    symbol: str
    asset_class: Literal["equity", "prediction_market"]
    venue: Literal["alpaca", "polymarket"]


class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"  # explicit "no trade" signal, still logged


class SignalLeg(BaseModel):
    instrument: Instrument
    direction: Direction
    weight: float | None = None  # relative sizing/hedge weight within a
    # spread — e.g. the hedge ratio for a StatArb pair leg; None for
    # single-instrument directional signals


class StatisticalBasisType(str, Enum):
    ZSCORE = "zscore"
    MODEL_PROBABILITY = "model_probability"
    BRIER_CALIBRATED = "brier_calibrated"
    TEXT_SIGNAL_SCORE = "text_signal_score"


class StatisticalBasis(BaseModel):
    type: StatisticalBasisType
    value: float
    supporting_metrics: dict[str, float] = Field(default_factory=dict)


def deterministic_signal_id(strategy_id: str, discriminator: str) -> UUID:
    """`uuid5(namespace=strategy_id, name=source_event_id)` from §2.1,
    translated to real `uuid.uuid5` (which needs a UUID namespace, not a
    string) the same way `deterministic_event_id` in contracts.py does: one
    uuid5 call over a composite string, rather than deriving a second-level
    namespace UUID from strategy_id first. Same determinism/collision
    properties, consistent construction with the rest of the codebase.

    `discriminator` is `str(source_event_id)` for event-triggered
    strategies, or `f"{strategy_version}:{generated_at.isoformat()}"` (at
    whatever bucket granularity the strategy fires on) for schedule-
    triggered strategies with no source event — see §2.1's "Idempotency,
    not just uniqueness" for why this must be deterministic, not `uuid4()`.
    """
    return uuid5(NAMESPACE_URL, f"{strategy_id}:{discriminator}")


class Signal(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    signal_id: UUID
    idempotency_key: str
    source_event_id: UUID | None = None
    strategy_id: str
    strategy_version: str
    generated_at: datetime
    legs: list[SignalLeg]
    confidence: float = Field(ge=0.0, le=1.0)
    statistical_basis: StatisticalBasis
    horizon: timedelta
    regime_context: str | None = None
