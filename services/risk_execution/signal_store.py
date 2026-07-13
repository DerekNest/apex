"""Signal persistence — ARCHITECTURE.md §2.1:

"`signals` carries a unique constraint on `signal_id` in Postgres, and
Risk/Execution's ingest path is `INSERT ... ON CONFLICT (signal_id) DO
NOTHING` before it ever evaluates whether to size the signal — so a
redelivered signal is a no-op, not a double-sized position."

This is the piece of that sentence that didn't exist as code until now:
`record_signal` is meant to be the very first thing Risk & Execution does
with an incoming Signal, before `RiskGate.evaluate_signal` — a signal that
was already recorded (a bus redelivery, not a new decision) short-circuits
here rather than getting re-evaluated and potentially re-sized.
"""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from common.signal_contracts import Signal
from risk_execution.models import SignalRow


async def record_signal(session: AsyncSession, signal: Signal) -> bool:
    """Returns True if this signal was newly recorded, False if it was
    already present (signal_id collision — a redelivery)."""
    stmt = (
        pg_insert(SignalRow)
        .values(
            signal_id=signal.signal_id,
            idempotency_key=signal.idempotency_key,
            source_event_id=signal.source_event_id,
            strategy_id=signal.strategy_id,
            strategy_version=signal.strategy_version,
            generated_at=signal.generated_at,
            legs=[leg.model_dump(mode="json") for leg in signal.legs],
            confidence=signal.confidence,
            statistical_basis=signal.statistical_basis.model_dump(mode="json"),
            horizon_seconds=signal.horizon.total_seconds(),
            regime_context=signal.regime_context,
        )
        .on_conflict_do_nothing(index_elements=["signal_id"])
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount > 0
