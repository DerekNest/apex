"""Open-position feedback from Risk & Execution back to strategies.

A strategy emits an entry and has no way to know whether the risk gate
approved it: the two live in different processes, and the only link was
one-way (signals stream). Strategies used to mark a pair as "in a
position" the moment it emitted the entry, so a rejected entry left them
believing in a position that never existed: they would not re-enter, and
later emitted a close for nothing.

This module is the return path: Risk & Execution records, per
(strategy, pair), whether a position is actually open, in Redis; the
strategy reads that before each daily decision and corrects its own state.
Redis (not Postgres) because strategy workers already read Redis
synchronously (see signal_service/regime_reader.py for why sync, and why
a URL rather than a client is what crosses the process boundary).

The strategy still never imports anything execution- or broker-related —
it reads one key that says "long", "short" or nothing.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Callable, NotRequired, TypedDict


class OpenPositionState(TypedDict):
    direction: int  # +1 long the spread (long Y), -1 short the spread
    opened_on: str  # ISO date
    hedge_ratio: NotRequired[float]  # the ratio the position was opened with, if the strategy sent one


def _key(strategy_id: str, pair_name: str) -> str:
    return f"open_position:{strategy_id}:{pair_name}"


async def record_open(
    redis_client, strategy_id: str, pair_name: str, direction: int, opened_on: date, hedge_ratio: float | None = None
) -> None:
    payload: OpenPositionState = {"direction": direction, "opened_on": opened_on.isoformat()}
    if hedge_ratio is not None:
        payload["hedge_ratio"] = hedge_ratio
    await redis_client.set(_key(strategy_id, pair_name), json.dumps(payload))


async def record_closed(redis_client, strategy_id: str, pair_name: str) -> None:
    await redis_client.delete(_key(strategy_id, pair_name))


def make_sync_position_reader(redis_url: str, strategy_id: str) -> Callable[[str], OpenPositionState | None]:
    import redis as redis_sync

    client = redis_sync.from_url(redis_url, decode_responses=True)

    def read(pair_name: str) -> OpenPositionState | None:
        raw = client.get(_key(strategy_id, pair_name))
        return json.loads(raw) if raw else None

    return read
