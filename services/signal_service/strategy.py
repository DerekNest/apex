"""The strategy plugin contract from ARCHITECTURE.md §1.2.

"every strategy implements `on_market_event(event) -> Signal | None`. It
has **no** reference to the execution client, the broker SDK, or the risk
service — those imports simply don't exist in the `signal` service's
dependency graph."

That structural guarantee is enforced by what this package does NOT do,
not by a lint rule: `signal_service` and everything under it never imports
an Alpaca/Polymarket order-placement client, and `requirements.txt` for
this service never lists one. A strategy physically cannot place an order
because the code to do so isn't reachable from here.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from common.contracts import MarketEvent
from common.signal_contracts import Signal


class Strategy(ABC):
    strategy_id: str
    strategy_version: str

    @abstractmethod
    def on_market_event(self, event: MarketEvent) -> Signal | None:
        """Evaluate one MarketEvent, returning a Signal or None.

        Runs inside a dedicated worker process (see runtime.py) — this
        method may hold whatever rolling state it needs across calls
        (a strategy instance lives for the process's lifetime, not just
        one invocation), but must not import or call anything execution-
        or broker-related.
        """
        raise NotImplementedError
