"""The strategy registry — ARCHITECTURE.md §1.3 and §4: the state machine
that makes "a strategy's own confidence is never sufficient authorization
to size capital" structurally true. Owns the one durable answer to
"is strategy X currently allowed to size capital," which Risk/Execution
reads and never re-derives (§1.4: "Risk/Execution only ever reads
StrategyStatus — it doesn't re-derive it. One writer, many readers.").

**State machine, as specified in §4 plus the initial-promotion case §4
doesn't spell out:**

- CANDIDATE (never yet validated) --pass--> LIVE directly. §4's "M
  consecutive passing windows" stricter re-promotion requirement is
  explicitly about a SHADOW strategy earning back LIVE status after
  decay — a brand-new strategy isn't re-earning anything, so a single
  passing walk-forward run is enough to go live. --fail--> stays
  CANDIDATE (tries again next scheduled run; §4's demotion counter is
  about LIVE strategies losing status, not candidates that simply
  haven't passed yet).
- LIVE --fail x N (default 3, consecutive)--> SHADOW, Discord alert.
  --pass--> resets the failure streak, stays LIVE.
- SHADOW --pass x M (default 5, consecutive, stricter than N)-->
  VALIDATING. --fail--> resets the pass streak, stays SHADOW (any single
  bad window breaks the streak — "N/M consecutive" means unbroken).
- VALIDATING (the "one more full walk-forward pass" §4 requires before
  actually going live) --pass--> LIVE. --fail--> back to SHADOW, pass
  streak reset.
- BENCHED is reached only via `record_error_budget_exhausted` (§1.2's
  error-budget case) or manual action — never automatically via a
  validation result, and a validation result arriving for an already-
  BENCHED strategy is logged but does not transition it (signal
  generation itself is paused; there's nothing to un-bench a stats-based
  check).

`metric_type` determines pass direction: higher-is-better for
sharpe/accuracy, lower-is-better for brier (§2.4's ValidationResult
carries whichever metric a strategy is scored on).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from common.alerts import send_discord_alert_direct
from common.validation_contracts import MetricType, StrategyStatus, ValidationResult
from validation.models import StrategyRegistrationRow, StrategyStatusHistoryRow, ValidationResultRow

logger = logging.getLogger(__name__)

LOWER_IS_BETTER: frozenset[MetricType] = frozenset({"brier"})

DEMOTION_COLOR = 15158332  # red
PROMOTION_COLOR = 3066993  # green
BENCHED_COLOR = 10038562  # dark red


class StrategyRegistry:
    def __init__(self, session_factory: async_sessionmaker, discord_webhook_url: str | None = None):
        self._session_factory = session_factory
        self._webhook_url = discord_webhook_url

    async def register(self, strategy_id: str, demotion_threshold: int = 3, promotion_threshold: int = 5) -> None:
        """Idempotent — a strategy already registered is left untouched
        (registering must not reset an established LIVE/SHADOW history)."""
        async with self._session_factory() as session:
            existing = await session.get(StrategyRegistrationRow, strategy_id)
            if existing is not None:
                return
            session.add(
                StrategyRegistrationRow(
                    strategy_id=strategy_id,
                    status=StrategyStatus.CANDIDATE.value,
                    demotion_threshold=demotion_threshold,
                    promotion_threshold=promotion_threshold,
                )
            )
            await session.commit()

    async def get_status(self, strategy_id: str) -> StrategyStatus | None:
        async with self._session_factory() as session:
            row = await session.get(StrategyRegistrationRow, strategy_id)
            return StrategyStatus(row.status) if row is not None else None

    def _passed(self, metric_type: MetricType, value: float, threshold: float) -> bool:
        if metric_type in LOWER_IS_BETTER:
            return value <= threshold
        return value >= threshold

    async def record_validation_result(
        self,
        strategy_id: str,
        window_start: datetime,
        window_end: datetime,
        metric_type: MetricType,
        value: float,
        threshold: float,
    ) -> ValidationResult:
        passed = self._passed(metric_type, value, threshold)

        async with self._session_factory() as session:
            row = await session.get(StrategyRegistrationRow, strategy_id)
            if row is None:
                raise ValueError(f"strategy {strategy_id!r} is not registered")

            from_status = StrategyStatus(row.status)
            to_status, consecutive_failures_snapshot = self._transition(row, from_status, passed)

            result_id = uuid.uuid4()
            session.add(
                ValidationResultRow(
                    result_id=result_id,
                    strategy_id=strategy_id,
                    window_start=window_start,
                    window_end=window_end,
                    metric_type=metric_type,
                    value=value,
                    threshold=threshold,
                    passed=passed,
                    consecutive_failures=consecutive_failures_snapshot,
                    resulting_status=to_status.value,
                )
            )

            row.status = to_status.value
            if to_status != from_status:
                # Explicit flush: the ValidationResultRow insert must hit
                # the DB before the StrategyStatusHistoryRow insert, since
                # the latter's validation_result_id is a foreign key to
                # it. validation_result_id is a raw UUID column, not a
                # mapped ORM relationship, so SQLAlchemy's unit-of-work
                # has no way to infer that ordering dependency on its own
                # — without this flush it sometimes emits the history
                # insert first and Postgres rejects it as a dangling FK.
                await session.flush()
                session.add(
                    StrategyStatusHistoryRow(
                        strategy_id=strategy_id,
                        from_status=from_status.value,
                        to_status=to_status.value,
                        reason=f"{metric_type}={value:.4f} vs threshold={threshold:.4f} (passed={passed})",
                        validation_result_id=result_id,
                    )
                )

            await session.commit()

        if to_status != from_status:
            await self._alert_transition(strategy_id, from_status, to_status, metric_type, value, threshold, consecutive_failures_snapshot)

        return ValidationResult(
            result_id=result_id,
            strategy_id=strategy_id,
            window_start=window_start,
            window_end=window_end,
            metric_type=metric_type,
            value=value,
            threshold=threshold,
            passed=passed,
            consecutive_failures=consecutive_failures_snapshot,
            resulting_status=to_status,
        )

    def _transition(
        self, row: StrategyRegistrationRow, from_status: StrategyStatus, passed: bool
    ) -> tuple[StrategyStatus, int]:
        """Mutates `row`'s counters in place (consecutive_failures /
        consecutive_passes) and returns (new_status, consecutive_failures
        snapshot to record on the ValidationResult row)."""
        if from_status == StrategyStatus.BENCHED:
            return from_status, row.consecutive_failures

        if from_status == StrategyStatus.CANDIDATE:
            if passed:
                row.consecutive_failures = 0
                return StrategyStatus.LIVE, 0
            return StrategyStatus.CANDIDATE, 0

        if from_status == StrategyStatus.LIVE:
            if passed:
                row.consecutive_failures = 0
                return StrategyStatus.LIVE, 0
            row.consecutive_failures += 1
            if row.consecutive_failures >= row.demotion_threshold:
                failures = row.consecutive_failures
                row.consecutive_failures = 0
                row.consecutive_passes = 0
                return StrategyStatus.SHADOW, failures
            return StrategyStatus.LIVE, row.consecutive_failures

        if from_status == StrategyStatus.SHADOW:
            if passed:
                row.consecutive_passes += 1
                if row.consecutive_passes >= row.promotion_threshold:
                    row.consecutive_passes = 0
                    return StrategyStatus.VALIDATING, 0
                return StrategyStatus.SHADOW, 0
            row.consecutive_passes = 0
            return StrategyStatus.SHADOW, 0

        if from_status == StrategyStatus.VALIDATING:
            if passed:
                return StrategyStatus.LIVE, 0
            return StrategyStatus.SHADOW, 0

        raise AssertionError(f"unreachable status: {from_status}")

    async def record_error_budget_exhausted(self, strategy_id: str, reason: str = "error_budget_exhausted") -> None:
        """Called from signal_service's StrategySupervisor.on_budget_exhausted
        hook (Phase 2) once wired up — a strategy that keeps hanging or
        throwing gets BENCHED regardless of its statistical performance,
        per §1.2's error-budget case."""
        async with self._session_factory() as session:
            row = await session.get(StrategyRegistrationRow, strategy_id)
            if row is None:
                raise ValueError(f"strategy {strategy_id!r} is not registered")
            from_status = StrategyStatus(row.status)
            if from_status == StrategyStatus.BENCHED:
                return

            row.status = StrategyStatus.BENCHED.value
            session.add(
                StrategyStatusHistoryRow(
                    strategy_id=strategy_id,
                    from_status=from_status.value,
                    to_status=StrategyStatus.BENCHED.value,
                    reason=reason,
                    validation_result_id=None,
                )
            )
            await session.commit()

        await send_discord_alert_direct(
            self._webhook_url,
            f"APEX: {strategy_id} BENCHED",
            description=reason,
            fields=[("strategy_id", strategy_id), ("from_status", from_status.value)],
            color=BENCHED_COLOR,
        )

    async def _alert_transition(
        self,
        strategy_id: str,
        from_status: StrategyStatus,
        to_status: StrategyStatus,
        metric_type: MetricType,
        value: float,
        threshold: float,
        consecutive_failures: int,
    ) -> None:
        demoted = to_status == StrategyStatus.SHADOW and from_status == StrategyStatus.LIVE
        color = DEMOTION_COLOR if demoted else PROMOTION_COLOR
        title = f"APEX: {strategy_id} {from_status.value} → {to_status.value}"
        await send_discord_alert_direct(
            self._webhook_url,
            title,
            fields=[
                ("strategy_id", strategy_id),
                ("metric", f"{metric_type}={value:.4f} (threshold {threshold:.4f})"),
                ("consecutive_failures", str(consecutive_failures)),
            ],
            color=color,
        )
