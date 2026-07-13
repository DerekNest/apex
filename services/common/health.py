"""Shared feed-health debouncing, used by all three ingestion processes.

Raw poll failures are debounced into up/degraded/down transitions so a
single blip doesn't fire a flapping alert — the same "don't act on a single
bad window" reasoning as the strategy demotion rule (ARCHITECTURE.md §4),
applied to a much tighter polling loop.
"""

from __future__ import annotations

from common.contracts import FeedStatus


class FeedHealthTracker:
    def __init__(self, degraded_after: int, down_after: int):
        self._degraded_after = degraded_after
        self._down_after = down_after
        self._consecutive_failures = 0
        self._status = FeedStatus.UP

    def record_success(self) -> FeedStatus | None:
        self._consecutive_failures = 0
        return self._transition(FeedStatus.UP)

    def record_failure(self) -> FeedStatus | None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._down_after:
            return self._transition(FeedStatus.DOWN)
        if self._consecutive_failures >= self._degraded_after:
            return self._transition(FeedStatus.DEGRADED)
        return None

    def _transition(self, new_status: FeedStatus) -> FeedStatus | None:
        if new_status == self._status:
            return None
        self._status = new_status
        return new_status
