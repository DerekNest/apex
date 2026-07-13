"""Bus-level event contracts shared by every ingestion process.

These are the `MarketEvent` / `FeedHealthEvent` types referenced in
ARCHITECTURE.md §1.1 and §5 but not fully schema'd there (that doc scoped
its data-contracts section to Signal/Position/RiskLimit). Defined here,
in Phase 1, because ingestion is the first thing that needs a concrete
shape to publish.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import UUID, uuid5, NAMESPACE_URL

from pydantic import BaseModel, Field


class AssetClass(str, Enum):
    EQUITY = "equity"
    PREDICTION_MARKET = "prediction_market"
    TEXT = "text"  # news/headline signals aren't an instrument class, but
    # they flow through the same bus and need a class to fill this field


class Venue(str, Enum):
    ALPACA = "alpaca"
    POLYMARKET = "polymarket"
    NEWS = "news"


class FeedStatus(str, Enum):
    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"


class MarketEventType(str, Enum):
    EQUITY_QUOTE = "equity_quote"
    PREDICTION_MARKET_SNAPSHOT = "prediction_market_snapshot"
    TEXT_SIGNAL = "text_signal"


def deterministic_event_id(source: str, symbol: str, observed_at: datetime, event_type: str) -> UUID:
    """Same construction rationale as Signal.signal_id (ARCHITECTURE.md §2.1):

    a producer retrying a publish after an ack failure must mint the same
    event_id, not a fresh one, so a downstream consumer's
    `INSERT ... ON CONFLICT DO NOTHING`-style dedup (or a Signal's
    source_event_id linkage) treats the retry as a no-op rather than a
    second, distinct event.
    """
    name = f"{source}:{symbol}:{event_type}:{observed_at.isoformat()}"
    return uuid5(NAMESPACE_URL, name)


class MarketEvent(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    event_id: UUID
    event_type: MarketEventType
    source: str  # "equities-ingest" | "polymarket-ingest" | "news-ingest"
    asset_class: AssetClass
    venue: Venue
    symbol: str  # equity ticker, polymarket condition_id, or news query key
    observed_at: datetime  # when the underlying tick/snapshot was captured
    published_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    payload: dict[str, Any]  # event_type-specific fields; producers build
    # these from a typed payload model (below) and `.model_dump(mode="json")`
    # them in, so validation happens at construction, not at the bus boundary


class FeedHealthEvent(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    event_id: UUID
    source: str
    status: FeedStatus
    detail: str | None = None
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ── typed payloads (validated at construction, flattened into MarketEvent.payload) ──


class EquityQuotePayload(BaseModel):
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    last_price: float | None = None


class PredictionMarketSnapshotPayload(BaseModel):
    question: str
    yes_price: float
    yes_token_id: str | None = None
    expiry_ts: float
    volume_24h: float
    best_bid: float | None = None
    best_ask: float | None = None
    bid_depth: float | None = None
    ask_depth: float | None = None


class TextSignalPayload(BaseModel):
    query: str  # the equity/topic context this headline set was fetched for
    headline: str
    published_at_source: datetime | None = None
    tfidf_score: float  # cosine similarity against the query's TF-IDF vector
