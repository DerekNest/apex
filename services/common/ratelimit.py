"""Token-bucket rate limiting + exponential backoff, shared by ingestion clients.

Built fresh in Phase 1 per the ARCHITECTURE.md §5 correction: neither
StatisticalArbitrageEngine's AlpacaClient nor sports-arb-bot's request loop
had real rate-limit handling to port (see apex-verify-repo-claims-before-porting
memory) — this is new code, not a port.

Polymarket's scan_agent.py, by contrast, already had a solid 429/backoff
pattern (Retry-After header + exponential backoff on connection errors) —
that one *is* ported close to verbatim in polymarket/scanner.py rather than
routed through this module, to avoid diverging from a proven implementation.
This module exists for equities-ingest, which had nothing to reuse.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

import aiohttp

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class TokenBucket:
    """Async token bucket. `rate` tokens are available per `per_seconds`."""

    def __init__(self, rate: int, per_seconds: float = 60.0, burst: int | None = None):
        if rate <= 0 or per_seconds <= 0:
            raise ValueError("rate and per_seconds must be positive")
        self._capacity = float(burst if burst is not None else rate)
        self._tokens = self._capacity
        self._refill_per_second = rate / per_seconds
        self._updated_at = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> None:
        async with self._lock:
            while True:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait_s = (tokens - self._tokens) / self._refill_per_second
                await asyncio.sleep(wait_s)

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._updated_at
        self._updated_at = now
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_per_second)


class BackoffExhausted(RuntimeError):
    def __init__(self, url: str, attempts: int):
        super().__init__(f"exhausted {attempts} attempts against {url}")
        self.url = url
        self.attempts = attempts


async def request_with_backoff(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    bucket: TokenBucket,
    max_retries: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    parse_json: Callable[[aiohttp.ClientResponse], Awaitable[dict | list]] | None = None,
    **kwargs,
) -> dict | list | None:
    """Issue one logical request against `url`, retrying on 429/5xx/network
    errors with exponential backoff, gated by `bucket` before every attempt
    (including retries — a retry still costs a token).

    Returns the parsed JSON body, or None on a non-retryable client error
    (4xx other than 429). Raises BackoffExhausted if every retry is spent
    on a retryable failure.
    """
    for attempt in range(max_retries):
        await bucket.acquire()
        try:
            async with session.request(method, url, timeout=aiohttp.ClientTimeout(total=10), **kwargs) as resp:
                if resp.status == 429:
                    wait = float(resp.headers.get("Retry-After", base_delay * (2**attempt)))
                    wait = min(wait, max_delay)
                    logger.warning("rate limited on %s — sleeping %.1fs (attempt %d/%d)", url, wait, attempt + 1, max_retries)
                    await asyncio.sleep(wait)
                    continue
                if resp.status in RETRYABLE_STATUS:
                    wait = min(base_delay * (2**attempt), max_delay)
                    logger.warning("http %d on %s — retry %d/%d in %.1fs", resp.status, url, attempt + 1, max_retries, wait)
                    await asyncio.sleep(wait)
                    continue
                if resp.status >= 400:
                    logger.error("non-retryable http %d on %s", resp.status, url)
                    return None
                if parse_json is not None:
                    return await parse_json(resp)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            wait = min(base_delay * (2**attempt), max_delay)
            logger.warning("request failed (%s) on %s — retry %d/%d in %.1fs", exc, url, attempt + 1, max_retries, wait)
            await asyncio.sleep(wait)

    raise BackoffExhausted(url, max_retries)
