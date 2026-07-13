"""Direct-to-Discord alerting, ported from sports-arb-bot's send_discord_alert
(embed shape: title/color/fields/footer, silent no-op with no webhook URL,
swallow send failures rather than raise).

Two legitimate callers, for two different reasons:

- **Ingestion** (common/publish.py), per ARCHITECTURE.md §5 ("Event bus /
  Redis is down"): used ONLY as the fallback when an ingestion process
  cannot even publish a FeedHealthEvent because the bus itself is
  unreachable — a plain HTTP call with no Redis dependency, so alerting
  survives a bus outage. Ordinary feed health transitions publish
  FeedHealthEvent onto the bus as normal, for the Alerting subscriber
  (§1.6, not yet built) to pick up.
- **Validation** (validation/registry.py), per §4: "a Discord alert fires
  via the sports-arb-bot pattern with the strategy id, the metric, the
  threshold, and the consecutive-failure count" on every demotion — this
  is Validation's normal, expected alert path, not a fallback. It calls
  this directly rather than through the Alerting subscriber for the same
  reason ingestion's bus-down case does: that subscriber service doesn't
  exist yet, and demotion alerts are explicitly required now.
"""

from __future__ import annotations

import logging

import aiohttp

logger = logging.getLogger(__name__)


async def send_discord_alert_direct(
    webhook_url: str | None,
    title: str,
    *,
    description: str | None = None,
    fields: list[tuple[str, str]] | None = None,
    color: int = 15158332,  # red — this path only fires for outage conditions
) -> None:
    if not webhook_url:
        logger.warning("no Discord webhook configured — skipping direct alert: %s", title)
        return

    embed: dict = {"title": title, "color": color}
    if description:
        embed["description"] = description
    if fields:
        embed["fields"] = [{"name": name, "value": value, "inline": True} for name, value in fields]

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(webhook_url, json={"embeds": [embed]}, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status >= 300:
                    logger.warning("discord webhook returned %d for alert %r", resp.status, title)
    except Exception as exc:
        logger.warning("failed to send direct Discord alert %r: %s", title, exc)
