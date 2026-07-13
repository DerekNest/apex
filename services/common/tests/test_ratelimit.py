import asyncio
import time

import pytest
from aiohttp import web

from common.ratelimit import BackoffExhausted, TokenBucket, request_with_backoff


async def test_token_bucket_allows_burst_up_to_capacity():
    bucket = TokenBucket(rate=10, per_seconds=1.0)
    start = time.monotonic()
    for _ in range(10):
        await bucket.acquire()
    elapsed = time.monotonic() - start
    assert elapsed < 0.05  # full burst capacity, no waiting


async def test_token_bucket_throttles_past_capacity():
    bucket = TokenBucket(rate=5, per_seconds=1.0)
    for _ in range(5):
        await bucket.acquire()
    start = time.monotonic()
    await bucket.acquire()  # bucket empty, must wait for refill
    elapsed = time.monotonic() - start
    assert elapsed > 0.1


async def test_request_with_backoff_retries_429_then_succeeds(aiohttp_client):
    attempts = {"count": 0}

    async def handler(request):
        attempts["count"] += 1
        if attempts["count"] < 3:
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/thing", handler)
    client = await aiohttp_client(app)

    bucket = TokenBucket(rate=100, per_seconds=1.0)
    result = await request_with_backoff(client.session, "GET", str(client.make_url("/thing")), bucket=bucket, base_delay=0.01)

    assert result == {"ok": True}
    assert attempts["count"] == 3


async def test_request_with_backoff_returns_none_on_non_retryable_4xx(aiohttp_client):
    async def handler(request):
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/missing", handler)
    client = await aiohttp_client(app)

    bucket = TokenBucket(rate=100, per_seconds=1.0)
    result = await request_with_backoff(client.session, "GET", str(client.make_url("/missing")), bucket=bucket, base_delay=0.01)

    assert result is None


async def test_request_with_backoff_raises_after_exhausting_retries(aiohttp_client):
    async def handler(request):
        return web.Response(status=503)

    app = web.Application()
    app.router.add_get("/down", handler)
    client = await aiohttp_client(app)

    bucket = TokenBucket(rate=100, per_seconds=1.0)
    with pytest.raises(BackoffExhausted):
        await request_with_backoff(
            client.session, "GET", str(client.make_url("/down")), bucket=bucket, max_retries=2, base_delay=0.01
        )
