"""polymarket-ingest — runs PolymarketScanner scan cycles on an interval and
publishes normalized MarketEvents onto the bus.

Isolated as its own process per ARCHITECTURE.md §1.1: a Polymarket outage
must not stall or crash equities-ingest or news-ingest.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import aiohttp

from common.bus import EventBus
from common.contracts import (
    AssetClass,
    MarketEvent,
    MarketEventType,
    PredictionMarketSnapshotPayload,
    Venue,
    deterministic_event_id,
)
from common.health import FeedHealthTracker
from common.logging import configure_logging
from common.publish import publish_health_transition, publish_with_fallback
from .config import PolymarketSettings
from .scanner import MarketSnapshot, PolymarketScanner, run_scan_cycle

SOURCE = "polymarket-ingest"
MARKET_EVENT_STREAM = "market-events"

logger = logging.getLogger(__name__)


def _to_market_event(snap: MarketSnapshot, observed_at: datetime) -> MarketEvent:
    payload = PredictionMarketSnapshotPayload(
        question=snap.question,
        yes_price=snap.yes_price,
        yes_token_id=snap.yes_token_id,
        expiry_ts=snap.expiry_ts,
        volume_24h=snap.volume_24h,
        best_bid=snap.book.best_bid if snap.book else None,
        best_ask=snap.book.best_ask if snap.book else None,
        bid_depth=snap.book.bid_depth if snap.book else None,
        ask_depth=snap.book.ask_depth if snap.book else None,
    )
    return MarketEvent(
        event_id=deterministic_event_id(
            SOURCE, snap.market_id, observed_at, MarketEventType.PREDICTION_MARKET_SNAPSHOT.value
        ),
        event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
        source=SOURCE,
        asset_class=AssetClass.PREDICTION_MARKET,
        venue=Venue.POLYMARKET,
        symbol=snap.market_id,
        observed_at=observed_at,
        payload=payload.model_dump(mode="json"),
    )


async def _scan_once(bus: EventBus, tracker: FeedHealthTracker, settings: PolymarketSettings) -> None:
    try:
        async with aiohttp.ClientSession() as session:
            scanner = PolymarketScanner(session)
            markets = await run_scan_cycle(scanner)
        transition = tracker.record_success()
    except Exception:
        logger.exception("polymarket scan cycle failed")
        transition = tracker.record_failure()
        markets = []

    if transition is not None:
        await publish_health_transition(bus, SOURCE, transition, settings.discord_webhook_url)

    observed_at = datetime.now(timezone.utc)
    for snap in markets:
        event = _to_market_event(snap, observed_at)
        await publish_with_fallback(bus, MARKET_EVENT_STREAM, event, settings.discord_webhook_url)

    logger.info("polymarket scan cycle published", extra={"market_count": len(markets)})


async def run(settings: PolymarketSettings) -> None:
    bus = EventBus.from_url(settings.redis_url)
    tracker = FeedHealthTracker(settings.degraded_after_failures, settings.down_after_failures)

    logger.info("polymarket-ingest starting")
    while True:
        await _scan_once(bus, tracker, settings)
        await asyncio.sleep(settings.polymarket_poll_interval_s)


def main() -> None:
    settings = PolymarketSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
