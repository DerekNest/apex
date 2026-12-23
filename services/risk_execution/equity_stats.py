"""EquityStatsTracker — Phase 7's per-pair trailing win/loss tracker,
feeding `RiskGate`'s `EquityTrailingStats` input from real realized trades
instead of the `equity_stats=None` placeholder every equity signal was
rejected on before this phase.

Mirrors `validation/decay_monitor.py`'s Redis rolling-window pattern
(LPUSH + LTRIM, same trailing-N-observations shape) rather than inventing
a second one — but this tracks a different, pair-specific quantity:
`DecayMonitor` tracks strategy-level daily returns for a Sharpe/Brier
tripwire; this tracks per-**pair** realized trade PnL for Kelly sizing's
win_rate/avg_win/avg_loss inputs (`RiskGate._size_equity`), which is a
per-pair statistic in `spread_kelly_size`'s own formula, not a strategy-
wide one — two different pairs traded by the same strategy can have very
different edges.

**`min_trades` default of 5** is a deliberate, explicit floor, not a
number that exists anywhere else in this codebase — Kelly-sizing off a
win_rate computed from 1-2 trades is a statistically meaningless input
(100% or 0% win rate from pure noise), and `spread_kelly_size` has no
sanity check of its own against that. Below `min_trades`, `current_stats`
returns None, and `RiskGate` then sizes the pair at its small fixed
bootstrap size (`common.kelly_sizing.size_equity_bootstrap`) instead of
rejecting it — rejecting would be a deadlock, since a pair can only build
this history by trading.
"""

from __future__ import annotations

import json

import redis.asyncio as redis

from risk_execution.risk_gate import EquityTrailingStats

DEFAULT_WINDOW_SIZE = 30
DEFAULT_MIN_TRADES = 5


def _pnl_key(pair_name: str) -> str:
    return f"equity_stats:pnl:{pair_name}"


class EquityStatsTracker:
    def __init__(self, redis_client: "redis.Redis", window_size: int = DEFAULT_WINDOW_SIZE, min_trades: int = DEFAULT_MIN_TRADES):
        self._redis = redis_client
        self._window_size = window_size
        self._min_trades = min_trades

    async def record_trade(self, pair_name: str, pnl: float) -> None:
        key = _pnl_key(pair_name)
        await self._redis.lpush(key, json.dumps(pnl))
        await self._redis.ltrim(key, 0, self._window_size - 1)

    async def current_stats(self, pair_name: str) -> EquityTrailingStats | None:
        raw = await self._redis.lrange(_pnl_key(pair_name), 0, -1)
        if len(raw) < self._min_trades:
            return None

        pnls = [json.loads(r) for r in raw]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        # With enough trades the stats are always returned, including the
        # one-sided cases (0.0 for the missing side). RiskGate tells them
        # apart: no wins -> Kelly is 0 and the pair is rejected (enough
        # evidence of no edge); no losses -> Kelly is undefined, the pair
        # keeps its bootstrap size. Returning None for both (as before)
        # made a pair that only ever lost look like one with no history.
        win_rate = len(wins) / len(pnls)
        avg_win = sum(wins) / len(wins) if wins else 0.0
        avg_loss = sum(losses) / len(losses) if losses else 0.0
        return EquityTrailingStats(win_rate=win_rate, avg_win=avg_win, avg_loss=avg_loss)
