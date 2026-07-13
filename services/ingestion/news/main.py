"""news-ingest — fetches headlines per configured query and publishes
TF-IDF-scored text signals onto the bus. No LLM calls anywhere in this
pipeline — see news/client.py for what was deliberately dropped from the
arbiter source, and why.

Isolated as its own process per ARCHITECTURE.md §1.1: a newsapi.org outage
must not stall or crash equities-ingest or polymarket-ingest.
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
    TextSignalPayload,
    Venue,
    deterministic_event_id,
)
from common.health import FeedHealthTracker
from common.logging import configure_logging
from common.publish import publish_health_transition, publish_with_fallback
from common.tfidf import TfidfIndex

from .client import fetch_headlines
from .config import NewsSettings

SOURCE = "news-ingest"
MARKET_EVENT_STREAM = "market-events"

# Below this cosine similarity, a headline's vocabulary overlap with the
# query is noise, not signal — newsapi's "everything" search is fuzzy
# full-text, not exact-match.
MIN_RELEVANCE_SCORE = 0.05

logger = logging.getLogger(__name__)


def _symbol_for(query: str) -> str:
    return query.strip().lower().replace(" ", "_")


def _parse_news_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


async def _score_query(session: aiohttp.ClientSession, settings: NewsSettings, query: str) -> list[MarketEvent]:
    headlines = await fetch_headlines(session, settings.news_api_key, query, settings.headlines_per_query)
    if not headlines:
        return []

    index = TfidfIndex([h["title"] for h in headlines])
    scores = index.score(query)
    observed_at = datetime.now(timezone.utc)
    symbol = _symbol_for(query)

    events = []
    for headline, score in zip(headlines, scores):
        if score < MIN_RELEVANCE_SCORE:
            continue
        payload = TextSignalPayload(
            query=query,
            headline=headline["title"],
            published_at_source=_parse_news_ts(headline.get("published_at")),
            tfidf_score=round(score, 4),
        )
        events.append(
            MarketEvent(
                event_id=deterministic_event_id(
                    SOURCE, f"{symbol}:{headline['title']}", observed_at, MarketEventType.TEXT_SIGNAL.value
                ),
                event_type=MarketEventType.TEXT_SIGNAL,
                source=SOURCE,
                asset_class=AssetClass.TEXT,
                venue=Venue.NEWS,
                symbol=symbol,
                observed_at=observed_at,
                payload=payload.model_dump(mode="json"),
            )
        )
    return events


async def _poll_once(bus: EventBus, tracker: FeedHealthTracker, settings: NewsSettings) -> None:
    try:
        async with aiohttp.ClientSession() as session:
            all_events: list[MarketEvent] = []
            for query in settings.queries:
                all_events.extend(await _score_query(session, settings, query))
        transition = tracker.record_success()
    except Exception:
        logger.exception("news poll failed")
        transition = tracker.record_failure()
        all_events = []

    if transition is not None:
        await publish_health_transition(bus, SOURCE, transition, settings.discord_webhook_url)

    for event in all_events:
        await publish_with_fallback(bus, MARKET_EVENT_STREAM, event, settings.discord_webhook_url)

    logger.info("news poll published", extra={"event_count": len(all_events)})


async def run(settings: NewsSettings) -> None:
    bus = EventBus.from_url(settings.redis_url)
    tracker = FeedHealthTracker(settings.degraded_after_failures, settings.down_after_failures)

    logger.info("news-ingest starting", extra={"queries": settings.queries})
    while True:
        await _poll_once(bus, tracker, settings)
        await asyncio.sleep(settings.news_poll_interval_s)


def main() -> None:
    settings = NewsSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
