"""Strategy runtime — the supervisor described in ARCHITECTURE.md §1.2.

Two independent failure-handling mechanisms, because two different failure
modes need two different mechanisms (quoting the doc directly):

- *Exceptions* are caught at a task-level boundary inside the worker
  process: logged, counted against that strategy's error budget, and do
  not crash the worker or affect other strategies.
- *Hangs* are not caught by try/except (a hang by definition never returns
  control) — each strategy runs in its own dedicated OS process, and the
  supervisor enforces a hard wall-clock timeout *from outside* that
  process. On timeout it SIGKILLs the worker and respawns a fresh one.

"one OS process per pool slot, sized to strategy count" — a strategy is
pinned to one dedicated worker process for the process's lifetime, not
spawned fresh per invocation, so a strategy instance may hold rolling
state (a price history buffer, a loaded model) across calls. Only a hang
costs that state, via the kill+respawn.

Postgres-backed `strategy_registry` writes (the actual LIVE→SHADOW/BENCHED
transition) are Validation's (Phase 3). This module tracks error budgets
in memory and exposes when a budget is exhausted via a callback — it does
not itself persist a status transition.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import queue
import time
from dataclasses import dataclass, field
from typing import Callable

from common.contracts import MarketEvent
from common.signal_contracts import Signal

from .strategy import Strategy

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_ERROR_BUDGET = 5  # consecutive exceptions/timeouts before BENCHED-recommended


@dataclass
class ErrorBudget:
    threshold: int = DEFAULT_ERROR_BUDGET
    consecutive_failures: int = 0

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def record_failure(self) -> bool:
        """Returns True the moment the budget is exhausted (edge-triggered,
        so a caller's BENCHED-recommendation callback fires once, not on
        every failure after threshold)."""
        self.consecutive_failures += 1
        return self.consecutive_failures == self.threshold


class _Sentinel:
    """Poison pill telling a worker process to exit its loop cleanly."""


_STOP = _Sentinel()


def _worker_main(strategy_cls: type[Strategy], strategy_kwargs: dict, task_queue: mp.Queue, result_queue: mp.Queue) -> None:
    strategy = strategy_cls(**strategy_kwargs)
    while True:
        item = task_queue.get()
        if isinstance(item, _Sentinel):
            return
        invocation_id, event = item
        try:
            signal = strategy.on_market_event(event)
            result_queue.put((invocation_id, "ok", signal))
        except Exception as exc:
            # Task-level exception boundary: logged with full context here
            # (in the worker, where the traceback is native) and reported
            # back rather than raised — a bad strategy must not crash its
            # own worker over a caught exception, only a hang does that.
            logger.exception(
                "strategy raised during on_market_event",
                extra={"strategy_id": getattr(strategy, "strategy_id", "?"), "invocation_id": invocation_id},
            )
            result_queue.put((invocation_id, "error", repr(exc)))


@dataclass
class _WorkerHandle:
    strategy_cls: type[Strategy]
    strategy_kwargs: dict
    strategy_id: str
    timeout_s: float
    error_budget: ErrorBudget = field(default_factory=ErrorBudget)
    process: mp.Process | None = None
    task_queue: mp.Queue | None = None
    result_queue: mp.Queue | None = None
    _invocation_counter: int = 0

    def start(self) -> None:
        self.task_queue = mp.Queue()
        self.result_queue = mp.Queue()
        self.process = mp.Process(
            target=_worker_main,
            args=(self.strategy_cls, self.strategy_kwargs, self.task_queue, self.result_queue),
            daemon=True,
        )
        self.process.start()

    def stop(self) -> None:
        if self.process is not None and self.process.is_alive():
            try:
                self.task_queue.put(_STOP, timeout=1.0)
                self.process.join(timeout=2.0)
            except Exception:
                pass
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=2.0)

    def kill_and_respawn(self) -> None:
        if self.process is not None:
            self.process.kill()  # SIGKILL — a hung worker isn't cooperating
            self.process.join(timeout=2.0)
        self.start()

    def submit(self, event: MarketEvent) -> int:
        self._invocation_counter += 1
        invocation_id = self._invocation_counter
        self.task_queue.put((invocation_id, event))
        return invocation_id

    def poll_result(self, invocation_id: int, deadline: float) -> tuple[str, object] | None:
        """Blocks (in the calling thread) until `deadline` (a time.monotonic()
        value) for a result matching `invocation_id`. Returns (status, payload)
        or None on timeout. Stale results from a since-killed prior invocation
        are discarded — they can't happen here since a respawn always gets
        fresh queues, but a slow-but-eventually-arriving response to an
        invocation we've already given up on is still possible and is
        discarded rather than misattributed to the next call.
        """
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                got_id, status, payload = self.result_queue.get(timeout=remaining)
            except queue.Empty:
                return None
            if got_id != invocation_id:
                continue
            return status, payload


class StrategySupervisor:
    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S, error_budget_threshold: int = DEFAULT_ERROR_BUDGET):
        self._timeout_s = timeout_s
        self._error_budget_threshold = error_budget_threshold
        self._workers: dict[str, _WorkerHandle] = {}
        self._on_budget_exhausted: Callable[[str], None] | None = None

    def on_budget_exhausted(self, callback: Callable[[str], None]) -> None:
        """Registered callback fired (with strategy_id) the moment a
        strategy's consecutive-failure count hits the threshold. Phase 3's
        Validation service is the eventual subscriber that turns this into
        a durable BENCHED transition + Discord alert; for now this is just
        the hook it will attach to.
        """
        self._on_budget_exhausted = callback

    def register(self, strategy_cls: type[Strategy], **strategy_kwargs) -> None:
        strategy_id = strategy_kwargs.get("strategy_id") or getattr(strategy_cls, "strategy_id", None)
        if not strategy_id:
            raise ValueError(f"{strategy_cls} must have a strategy_id (class attribute or kwarg)")
        handle = _WorkerHandle(
            strategy_cls=strategy_cls,
            strategy_kwargs=strategy_kwargs,
            strategy_id=strategy_id,
            timeout_s=self._timeout_s,
            error_budget=ErrorBudget(threshold=self._error_budget_threshold),
        )
        self._workers[strategy_id] = handle

    def start_all(self) -> None:
        for handle in self._workers.values():
            handle.start()

    def stop_all(self) -> None:
        for handle in self._workers.values():
            handle.stop()

    def dispatch(self, event: MarketEvent) -> list[Signal]:
        """Sends `event` to every registered strategy's worker and blocks
        (per worker, sequentially) up to `timeout_s` for a response.
        Returns whatever Signals came back; a timed-out or errored
        strategy simply contributes nothing to this invocation's result,
        it does not stop other strategies' evaluation.
        """
        signals: list[Signal] = []
        pending: list[tuple[_WorkerHandle, int]] = []

        for handle in self._workers.values():
            invocation_id = handle.submit(event)
            pending.append((handle, invocation_id))

        for handle, invocation_id in pending:
            deadline = time.monotonic() + handle.timeout_s
            result = handle.poll_result(invocation_id, deadline)

            if result is None:
                logger.error("strategy timed out — killing and respawning worker", extra={"strategy_id": handle.strategy_id})
                self._record_failure(handle)
                handle.kill_and_respawn()
                continue

            status, payload = result
            if status == "error":
                logger.error(
                    "strategy invocation errored", extra={"strategy_id": handle.strategy_id, "error": payload}
                )
                self._record_failure(handle)
                continue

            handle.error_budget.record_success()
            if payload is not None:
                signals.append(payload)

        return signals

    def _record_failure(self, handle: _WorkerHandle) -> None:
        exhausted = handle.error_budget.record_failure()
        if exhausted and self._on_budget_exhausted is not None:
            self._on_budget_exhausted(handle.strategy_id)
