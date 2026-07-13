"""Publish helpers shared by all three ingestion processes: publish with a
direct-Discord fallback if the bus itself is unreachable (ARCHITECTURE.md
§5, "Event bus / Redis is down"), and the FeedHealthEvent transition publish
that every process fires through the same fallback path.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from pydantic import BaseModel

from common.alerts import send_discord_alert_direct
from common.bus import EventBus
from common.contracts import FeedHealthEvent, FeedStatus

logger = logging.getLogger(__name__)

FEED_HEALTH_STREAM = "feed-health"


async def publish_with_fallback(bus: EventBus, stream: str, event: BaseModel, webhook_url: str | None) -> bool:
    try:
        await bus.publish(stream, event)
        return True
    except Exception as exc:
        logger.error("bus publish failed on %s: %s", stream, exc)
        await send_discord_alert_direct(
            webhook_url,
            f"APEX: {getattr(event, 'source', 'ingestion')} cannot reach the event bus",
            description=str(exc),
        )
        return False


async def publish_health_transition(bus: EventBus, source: str, status: FeedStatus, webhook_url: str | None) -> None:
    event = FeedHealthEvent(event_id=uuid4(), source=source, status=status)
    if await publish_with_fallback(bus, FEED_HEALTH_STREAM, event, webhook_url):
        logger.info("feed health transition", extra={"status": status.value, "source": source})
