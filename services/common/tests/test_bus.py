import asyncio

import fakeredis
import pytest
from pydantic import BaseModel

from common.bus import EventBus


class Dummy(BaseModel):
    value: int


@pytest.fixture
async def bus():
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield EventBus(client)
    await client.aclose()


async def test_publish_then_consume_acks(bus):
    await bus.publish("s", Dummy(value=1))

    seen = []

    async def handler(entry_id, data):
        seen.append(data)

    stop = asyncio.Event()

    async def consume_briefly():
        task = asyncio.create_task(bus.consume("s", "group1", "consumer1", handler, stop_event=stop, block_ms=100))
        await asyncio.sleep(0.3)
        stop.set()
        await task

    await consume_briefly()

    assert seen == [{"value": 1}]
    pending = await bus._redis.xpending_range("s", "group1", min="-", max="+", count=10)
    assert pending == []  # handler succeeded, entry was acked


async def test_failed_handler_leaves_entry_pending_for_reclaim(bus):
    await bus.publish("s", Dummy(value=2))

    async def failing_handler(entry_id, data):
        raise RuntimeError("boom")

    stop = asyncio.Event()
    task = asyncio.create_task(bus.consume("s", "group2", "consumer1", failing_handler, stop_event=stop, block_ms=100))
    await asyncio.sleep(0.3)
    stop.set()
    await task

    pending = await bus._redis.xpending_range("s", "group2", min="-", max="+", count=10)
    assert len(pending) == 1  # never acked because the handler raised


async def test_startup_reclaims_entries_orphaned_by_dead_consumer(bus):
    await bus.ensure_group("s", "group3")
    await bus.publish("s", Dummy(value=3))

    # simulate a dead consumer that read but never acked
    await bus._redis.xreadgroup("group3", "dead-consumer", {"s": ">"}, count=10)

    seen = []

    async def handler(entry_id, data):
        seen.append(data)

    stop = asyncio.Event()
    task = asyncio.create_task(
        bus.consume("s", "group3", "consumer-new", handler, idle_reclaim_ms=0, stop_event=stop, block_ms=100)
    )
    await asyncio.sleep(0.3)
    stop.set()
    await task

    assert seen == [{"value": 3}]


async def test_entry_past_max_redelivery_moves_to_dlq(bus):
    await bus.ensure_group("s", "group4")
    await bus.publish("s", Dummy(value=4))

    # deliver it 6 times to a dead consumer via repeated claim, past max_redelivery=5
    resp = await bus._redis.xreadgroup("group4", "dead", {"s": ">"}, count=10)
    entry_id = resp[0][1][0][0]
    for _ in range(5):
        await bus._redis.xclaim("s", "group4", "dead", min_idle_time=0, message_ids=[entry_id])

    async def handler(entry_id, data):
        pytest.fail("handler should not run for an entry already past max redelivery")

    stop = asyncio.Event()
    task = asyncio.create_task(
        bus.consume("s", "group4", "consumer-new", handler, idle_reclaim_ms=0, max_redelivery=5, stop_event=stop, block_ms=100)
    )
    await asyncio.sleep(0.3)
    stop.set()
    await task

    dlq = await bus._redis.xrange("s:dlq", min="-", max="+")
    assert len(dlq) == 1
