"""Continuous live decay monitor — ARCHITECTURE.md §4 mechanism 2:

"As paper fills land, a rolling trailing-N-trade (or trailing-N-day)
Sharpe/Brier is maintained in Redis and recomputed on every fill — this is
*not* a full walk-forward re-fit, just a live performance tripwire against
the strategy's already-validated model."

**Not yet wired to a live fills feed.** Phase 4 (Risk & Execution) is what
produces fills, and doesn't exist yet. Built generically now so Phase 4
has something to call into: `record_return` / `record_probability_outcome`
are the two ingest points (Sharpe-scored strategies vs. Brier-scored
ones), `current_sharpe` / `current_brier` recompute from whatever's
currently in the trailing window, and `check_and_record_decay` is the glue
that forwards a decay-monitor score into `StrategyRegistry` exactly like a
walk-forward `FoldResult` would (§4: demotion can be triggered "from
either mechanism").

**§5's Redis-down recovery is also not implemented here**, for the same
reason: "the monitor treats an empty window as 'rebuild,' not 'clean,' and
reconstructs its rolling state from the trailing fills already durably
stored in Postgres" needs a fills table, which is Phase 4's territory too.
The rolling-window mechanism itself is complete and tested; the two things
it will eventually be wired to (a live fills stream, and Postgres-backed
disaster recovery) don't exist yet to wire it to.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pandas as pd
import redis.asyncio as redis

from common.validation_contracts import MetricType
from validation.metrics import annualized_sharpe, brier_score
from validation.registry import StrategyRegistry

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_SIZE = 30  # trailing N observations, per strategy


def _returns_key(strategy_id: str) -> str:
    return f"decay:returns:{strategy_id}"


def _prob_outcome_key(strategy_id: str) -> str:
    return f"decay:prob_outcomes:{strategy_id}"


class DecayMonitor:
    def __init__(self, redis_client: "redis.Redis", window_size: int = DEFAULT_WINDOW_SIZE):
        self._redis = redis_client
        self._window_size = window_size

    async def record_return(self, strategy_id: str, daily_return: float) -> None:
        key = _returns_key(strategy_id)
        await self._redis.lpush(key, json.dumps(daily_return))
        await self._redis.ltrim(key, 0, self._window_size - 1)

    async def record_probability_outcome(self, strategy_id: str, predicted_probability: float, realized_outcome: float) -> None:
        key = _prob_outcome_key(strategy_id)
        await self._redis.lpush(key, json.dumps({"p": predicted_probability, "y": realized_outcome}))
        await self._redis.ltrim(key, 0, self._window_size - 1)

    async def current_sharpe(self, strategy_id: str) -> float | None:
        raw = await self._redis.lrange(_returns_key(strategy_id), 0, -1)
        if not raw:
            return None
        returns = pd.Series([json.loads(r) for r in raw])
        return annualized_sharpe(returns)

    async def current_brier(self, strategy_id: str) -> float | None:
        raw = await self._redis.lrange(_prob_outcome_key(strategy_id), 0, -1)
        if not raw:
            return None
        pairs = [json.loads(r) for r in raw]
        return brier_score([p["p"] for p in pairs], [p["y"] for p in pairs])

    async def observation_count(self, strategy_id: str, metric_type: MetricType) -> int:
        key = _returns_key(strategy_id) if metric_type == "sharpe" else _prob_outcome_key(strategy_id)
        return await self._redis.llen(key)


async def check_and_record_decay(
    monitor: DecayMonitor,
    registry: StrategyRegistry,
    strategy_id: str,
    metric_type: MetricType,
    threshold: float,
    min_observations: int = 10,
):
    """Reads the current rolling score and — if enough observations have
    accumulated — forwards it into the registry exactly like a walk-forward
    FoldResult would, so decay-monitor-triggered demotions go through the
    identical state machine and audit trail as scheduled re-validation.
    Returns None (not enough data yet) or the ValidationResult recorded.

    `window_start`/`window_end` are both "now": unlike a walk-forward fold,
    a rolling list of trailing observations doesn't carry per-observation
    timestamps in this implementation, so there's no real window start to
    report — this is an acknowledged approximation, not a bug: the
    ValidationResult row still records a real, ground-truth score, it just
    can't say precisely which calendar period it covers.
    """
    count = await monitor.observation_count(strategy_id, metric_type)
    if count < min_observations:
        return None

    if metric_type == "sharpe":
        value = await monitor.current_sharpe(strategy_id)
    elif metric_type == "brier":
        value = await monitor.current_brier(strategy_id)
    else:
        raise ValueError(f"unsupported metric_type for decay monitoring: {metric_type!r}")

    if value is None:
        return None

    now = datetime.now(timezone.utc)
    return await registry.record_validation_result(strategy_id, now, now, metric_type, value, threshold)
