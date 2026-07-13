"""A sync Redis-backed regime reader for `RegimeGatedTCNStrategy`.

**Why this has to be a separate, lazily-constructed piece, not just "pass
a Redis client in."** Strategies are instantiated inside a
`multiprocessing` worker process (`signal_service/runtime.py`'s
`_worker_main`), via kwargs that get pickled in the parent and unpickled
in the child. A bound closure over a live Redis connection — or the
connection object itself — doesn't survive that trip in general (sockets
aren't picklable, and even if they superficially were, the connection
wouldn't be usable after the fork/spawn boundary). So `RegimeGatedTCNStrategy`
takes a plain `redis_url` string (which *is* picklable) and builds its own
sync `redis.Redis` client fresh, inside `__init__`, which runs in the
worker process after unpickling — not in the parent.

Sync, not `redis.asyncio`: `Strategy.on_market_event` is a synchronous
method (worker processes call it directly, no event loop inside the
worker), so the regime lookup it makes has to be synchronous too.
`redis-py`'s sync client ships in the same `redis` package already used
everywhere else in this codebase for the async client — no new dependency.
"""

from __future__ import annotations

from typing import Callable

REGIME_REDIS_KEY = "regime:prediction_market"


def make_sync_regime_reader(redis_url: str) -> Callable[[], str | None]:
    import redis as redis_sync

    client = redis_sync.from_url(redis_url, decode_responses=True)

    def read() -> str | None:
        return client.get(REGIME_REDIS_KEY)

    return read
