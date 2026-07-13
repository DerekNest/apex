"""Live-push WebSocket bridge — ARCHITECTURE.md §1.5: "subscribes to
Redis pub/sub (or a lightweight WebSocket bridge off the Redis Streams
consumer group) for live position/PnL/regime updates." No dashboard-
consumable pub/sub channel exists anywhere in this codebase — every
producer publishes onto Redis Streams (common/bus.py), so this is the
Streams-consumer-group variant the doc names as the alternative.

One background asyncio task (started from main.py's lifespan) consumes
`market-events` and `feed-health` under a dedicated `dashboard-ws`
consumer group and fans each event out to every currently-connected
browser WebSocket — not one consumer group per browser tab, which would
be wasteful and a poor fit for Redis Streams' per-consumer offset
tracking against many short-lived connections. A second lightweight loop
polls the `regime:prediction_market` Redis key (written by
signal_service's regime_classifier, see REGIME_REDIS_KEY there) since
that's a plain key, not a stream entry, and only broadcasts on change.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import WebSocket

from common.bus import EventBus

logger = logging.getLogger(__name__)

MARKET_EVENT_STREAM = "market-events"
FEED_HEALTH_STREAM = "feed-health"
CONSUMER_GROUP = "dashboard-ws"
REGIME_REDIS_KEY = "regime:prediction_market"
REGIME_POLL_INTERVAL_S = 5.0


class ConnectionManager:
    def __init__(self):
        self._connections: set[WebSocket] = set()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self._connections.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self._connections.discard(websocket)

    async def broadcast(self, message: dict) -> None:
        dead = []
        for ws in list(self._connections):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    @property
    def connection_count(self) -> int:
        return len(self._connections)


manager = ConnectionManager()


async def _handle_market_event(entry_id: str, data: dict) -> None:
    await manager.broadcast({"type": "market_event", "data": data})


async def _handle_feed_health(entry_id: str, data: dict) -> None:
    await manager.broadcast({"type": "feed_health", "data": data})


async def _regime_poll_loop(redis_client, stop_event: asyncio.Event, interval_s: float) -> None:
    last_label = None
    while not stop_event.is_set():
        try:
            label = await redis_client.get(REGIME_REDIS_KEY)
            if label != last_label:
                last_label = label
                await manager.broadcast({"type": "regime", "data": {"label": label}})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("regime poll failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass


class LiveBridge:
    """Owns the background consume/poll tasks. Accepts a pre-built Redis
    client (fakeredis in tests) so tests don't need a real Redis instance
    — only `redis_url` is used in production, where main.py constructs
    this with no `redis_client` override."""

    def __init__(self, redis_url: str | None = None, redis_client=None, regime_poll_interval_s: float = REGIME_POLL_INTERVAL_S):
        self._redis_url = redis_url
        self._redis_client = redis_client
        self._regime_poll_interval_s = regime_poll_interval_s
        self._bus: EventBus | None = None
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        if self._redis_client is None:
            import redis.asyncio as redis

            self._redis_client = redis.from_url(self._redis_url, decode_responses=True)
        self._bus = EventBus(self._redis_client)

        self._tasks = [
            asyncio.create_task(
                self._bus.consume(
                    MARKET_EVENT_STREAM, CONSUMER_GROUP, "dashboard-1", _handle_market_event, stop_event=self._stop_event
                )
            ),
            asyncio.create_task(
                self._bus.consume(
                    FEED_HEALTH_STREAM, CONSUMER_GROUP, "dashboard-1", _handle_feed_health, stop_event=self._stop_event
                )
            ),
            asyncio.create_task(_regime_poll_loop(self._redis_client, self._stop_event, self._regime_poll_interval_s)),
        ]

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
