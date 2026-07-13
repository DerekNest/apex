from __future__ import annotations

from common.config import BaseIngestionSettings


class PolymarketSettings(BaseIngestionSettings):
    # A full scan cycle paginates Gamma and then fetches order-book depth
    # per qualified market (concurrency-bounded) — this is a slower, bulkier
    # cycle than an equities quote poll, so the default interval is minutes,
    # not seconds.
    polymarket_poll_interval_s: float = 120.0
    degraded_after_failures: int = 1
    down_after_failures: int = 3
