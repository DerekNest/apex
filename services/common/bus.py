"""Redis Streams event bus — the thin publish/subscribe interface named in
ARCHITECTURE.md §3 ("the bus is accessed through a thin internal publish/
subscribe interface in each service specifically so [a future Kafka] swap
doesn't require touching strategy or service logic").

Implements the full §3.1 consumer-group contract:

1. XREADGROUP under a group name specific to the caller, never plain XREAD.
2. XACK only after `handler` returns without raising — the handler owns the
   durability guarantee ("ack after the resulting write is durably
   committed"), this loop just enforces ack-after-success.
3. On startup, XPENDING + XCLAIM reclaims entries left idle past a threshold
   by a previous, now-dead instance of the same consumer group.
4. A background reaper runs XAUTOCLAIM periodically, not just at startup,
   to catch entries orphaned by a mid-session crash.
5. Past `max_redelivery` attempts, an entry moves to `{stream}:dlq` instead
   of being reclaimed forever.

Built in Phase 1 (ingestion is the first publisher) but the consumer side
is implemented now rather than deferred to Phase 2, since every future
consumer (Signal, Validation, Dashboard bridge, Alerting) follows this
identical contract — it's bus infrastructure, not strategy-specific.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

import redis.asyncio as redis
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from pydantic import BaseModel

logger = logging.getLogger(__name__)

DEFAULT_IDLE_RECLAIM_MS = 30_000
DEFAULT_MAX_REDELIVERY = 5
DEFAULT_REAPER_INTERVAL_S = 15.0

EntryHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class EventBus:
    def __init__(self, redis_client: "redis.Redis"):
        self._redis = redis_client

    @classmethod
    def from_url(cls, url: str) -> "EventBus":
        return cls(redis.from_url(url, decode_responses=True))

    async def aclose(self) -> None:
        await self._redis.aclose()

    async def publish(self, stream: str, event: BaseModel) -> str:
        """XADD `event` as a single JSON field. Returns the stream entry id."""
        entry_id = await self._redis.xadd(stream, {"data": event.model_dump_json()})
        return entry_id

    async def ensure_group(self, stream: str, group: str) -> None:
        try:
            await self._redis.xgroup_create(stream, group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def consume(
        self,
        stream: str,
        group: str,
        consumer_name: str,
        handler: EntryHandler,
        *,
        idle_reclaim_ms: int = DEFAULT_IDLE_RECLAIM_MS,
        max_redelivery: int = DEFAULT_MAX_REDELIVERY,
        reaper_interval_s: float = DEFAULT_REAPER_INTERVAL_S,
        block_ms: int = 5_000,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        await self.ensure_group(stream, group)
        stop_event = stop_event or asyncio.Event()

        await self._reclaim_startup(stream, group, consumer_name, idle_reclaim_ms, max_redelivery, handler)

        reaper = asyncio.create_task(
            self._reaper_loop(
                stream, group, consumer_name, idle_reclaim_ms, max_redelivery, handler, reaper_interval_s, stop_event
            )
        )
        try:
            while not stop_event.is_set():
                try:
                    resp = await self._redis.xreadgroup(group, consumer_name, {stream: ">"}, count=10, block=block_ms)
                except RedisTimeoutError:
                    # redis-py (confirmed on 8.0.1, isolated with a minimal
                    # reproduction outside this codebase) can raise a
                    # client-side TimeoutError right at the boundary of a
                    # BLOCK-ing XREADGROUP finishing empty, instead of
                    # returning None the way a real Redis server's nil
                    # response should resolve. Functionally this IS an
                    # empty read — the block period elapsed with nothing
                    # new — so it's handled identically to `resp` being
                    # falsy below, not treated as a real connection error.
                    resp = None
                if not resp:
                    # A real Redis server blocks server-side for up to
                    # block_ms and returns nil on timeout, which is itself a
                    # cooperative yield point. Some client/server
                    # implementations (e.g. fakeredis's async emulation, as
                    # of this writing) resolve an empty read instantly
                    # instead of honoring `block`, which would otherwise
                    # spin this loop at 100% CPU with no genuine suspension
                    # point for the rest of the event loop. This sleep is
                    # the defensive floor against that — cheap in the
                    # normal case where the client actually blocked.
                    await asyncio.sleep(0.01)
                    continue
                for _stream_name, entries in resp:
                    for entry_id, fields in entries:
                        await self._process_entry(stream, group, entry_id, fields, handler)
        finally:
            stop_event.set()
            reaper.cancel()
            try:
                await reaper
            except asyncio.CancelledError:
                pass

    async def _process_entry(
        self, stream: str, group: str, entry_id: str, fields: dict[str, Any], handler: EntryHandler
    ) -> None:
        try:
            data = json.loads(fields["data"])
        except (KeyError, json.JSONDecodeError) as exc:
            logger.error("malformed entry %s on %s: %s — acking to drop it", entry_id, stream, exc)
            await self._redis.xack(stream, group, entry_id)
            return
        try:
            await handler(entry_id, data)
        except Exception:
            logger.exception("handler failed for %s on %s — leaving unacked for reclaim/redelivery", entry_id, stream)
            return
        await self._redis.xack(stream, group, entry_id)

    async def _reclaim_startup(
        self, stream: str, group: str, consumer_name: str, idle_ms: int, max_redelivery: int, handler: EntryHandler
    ) -> None:
        pending = await self._redis.xpending_range(stream, group, min="-", max="+", count=1000)
        stale_ids = [p["message_id"] for p in pending if p["time_since_delivered"] >= idle_ms]
        if not stale_ids:
            return
        delivery_counts = {p["message_id"]: p["times_delivered"] for p in pending}
        claimed = await self._redis.xclaim(stream, group, consumer_name, min_idle_time=0, message_ids=stale_ids)
        for entry_id, fields in claimed:
            if delivery_counts.get(entry_id, 1) > max_redelivery:
                await self._move_to_dlq(stream, group, entry_id, fields)
                continue
            await self._process_entry(stream, group, entry_id, fields, handler)

    async def _reaper_loop(
        self,
        stream: str,
        group: str,
        consumer_name: str,
        idle_ms: int,
        max_redelivery: int,
        handler: EntryHandler,
        interval_s: float,
        stop_event: asyncio.Event,
    ) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.sleep(interval_s)
                cursor = "0-0"
                while True:
                    cursor, claimed, _deleted = await self._redis.xautoclaim(
                        stream, group, consumer_name, min_idle_time=idle_ms, start_id=cursor, count=100
                    )
                    for entry_id, fields in claimed:
                        await self._route_reclaimed(stream, group, entry_id, fields, max_redelivery, handler)
                    if cursor == "0-0" or not claimed:
                        break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reaper loop error on %s/%s", stream, group)

    async def _route_reclaimed(
        self, stream: str, group: str, entry_id: str, fields: dict[str, Any], max_redelivery: int, handler: EntryHandler
    ) -> None:
        pending = await self._redis.xpending_range(stream, group, min=entry_id, max=entry_id, count=1)
        times_delivered = pending[0]["times_delivered"] if pending else 1
        if times_delivered > max_redelivery:
            await self._move_to_dlq(stream, group, entry_id, fields)
            return
        await self._process_entry(stream, group, entry_id, fields, handler)

    async def _move_to_dlq(self, stream: str, group: str, entry_id: str, fields: dict[str, Any]) -> None:
        dlq_stream = f"{stream}:dlq"
        logger.error("entry %s on %s exceeded max redelivery — moving to %s", entry_id, stream, dlq_stream)
        await self._redis.xadd(dlq_stream, {**fields, "_original_stream": stream, "_original_id": entry_id})
        await self._redis.xack(stream, group, entry_id)
