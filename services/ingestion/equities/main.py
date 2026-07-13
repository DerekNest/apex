"""equities-ingest — polls Alpaca latest quotes for a configured symbol
universe and publishes normalized MarketEvents onto the bus.

Isolated as its own process per ARCHITECTURE.md §1.1: a rate-limit backoff
or network stall here must not affect polymarket-ingest or news-ingest.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from common.bus import EventBus
from common.contracts import (
    AssetClass,
    EquityQuotePayload,
    MarketEvent,
    MarketEventType,
    Venue,
    deterministic_event_id,
)
from common.health import FeedHealthTracker
from common.logging import configure_logging
from common.publish import publish_health_transition, publish_with_fallback
from .alpaca_client import AlpacaClient
from .config import EquitiesSettings

SOURCE = "equities-ingest"
MARKET_EVENT_STREAM = "market-events"

logger = logging.getLogger(__name__)


def _parse_alpaca_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        body = ts[:-1] if ts.endswith("Z") else ts
        if "." in body:
            date_part, frac = body.split(".", 1)
            frac = frac[:6].ljust(6, "0")
            body = f"{date_part}.{frac}"
        return datetime.fromisoformat(f"{body}+00:00")
    except ValueError:
        logger.warning("could not parse Alpaca timestamp %r", ts)
        return None


async def _poll_once(client: AlpacaClient, bus: EventBus, tracker: FeedHealthTracker, settings: EquitiesSettings) -> None:
    try:
        quotes = await client.get_latest_quotes(settings.symbols)
        transition = tracker.record_success()
    except Exception:
        logger.exception("quote poll failed")
        transition = tracker.record_failure()
        quotes = {}

    if transition is not None:
        await publish_health_transition(bus, SOURCE, transition, settings.discord_webhook_url)

    now = datetime.now(timezone.utc)
    for symbol, q in quotes.items():
        payload = EquityQuotePayload(
            bid=q.get("bp", 0.0),
            ask=q.get("ap", 0.0),
            bid_size=q.get("bs", 0.0),
            ask_size=q.get("as", 0.0),
        )
        observed_at = _parse_alpaca_ts(q.get("t")) or now
        event = MarketEvent(
            event_id=deterministic_event_id(SOURCE, symbol, observed_at, MarketEventType.EQUITY_QUOTE.value),
            event_type=MarketEventType.EQUITY_QUOTE,
            source=SOURCE,
            asset_class=AssetClass.EQUITY,
            venue=Venue.ALPACA,
            symbol=symbol,
            observed_at=observed_at,
            payload=payload.model_dump(mode="json"),
        )
        await publish_with_fallback(bus, MARKET_EVENT_STREAM, event, settings.discord_webhook_url)


async def run(settings: EquitiesSettings) -> None:
    bus = EventBus.from_url(settings.redis_url)
    tracker = FeedHealthTracker(settings.degraded_after_failures, settings.down_after_failures)

    async with AlpacaClient(
        settings.alpaca_api_key,
        settings.alpaca_api_secret,
        settings.alpaca_trading_base_url,
        settings.alpaca_data_base_url,
        settings.alpaca_rate_limit_per_minute,
    ) as client:
        logger.info("equities-ingest starting", extra={"symbols": settings.symbols})
        while True:
            await _poll_once(client, bus, tracker, settings)
            await asyncio.sleep(settings.equities_poll_interval_s)


def main() -> None:
    settings = EquitiesSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
