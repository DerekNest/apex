"""ExecutionEngine — places orders for RiskGate-approved decisions.

**Equities**: real order placement via AlpacaExecutionClient. Whether
that client is pointed at Alpaca's paper or live endpoint was already
decided once, at client construction time, by
`risk_execution.config.resolve_alpaca_base_url` — that's the single
source of truth for live-vs-paper (see that module's docstring for why a
second independent check here would just reintroduce the two-knobs-that-
can-disagree problem it was built to avoid). This engine does not
re-decide that.

**Polymarket**: `PolymarketExecutionClient` below deliberately does not
implement live order placement. Real Polymarket execution needs on-chain
wallet infrastructure (private key custody, USDC funding, gas, CLOB order
signing via EIP-712) that this codebase does not build in this pass — see
risk_execution/config.py's `ENABLE_LIVE_POLYMARKET_EXECUTION` comment for
the operational/legal prerequisites. There is also no Polymarket
paper-trading endpoint the way Alpaca has one, so even approved
prediction-market decisions are logged, not simulated-filled anywhere —
worth being explicit about rather than silently no-op-ing into something
that looks like it did more than it did.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from common.execution_contracts import Position, PositionLeg, PositionStatus
from common.kelly_sizing import EquitySizingDecision
from common.signal_contracts import Direction, Signal
from risk_execution.alpaca_execution_client import AlpacaExecutionClient
from risk_execution.risk_gate import RiskDecision

logger = logging.getLogger(__name__)


class PolymarketExecutionClient:
    """Deliberately unimplemented — see module docstring. Exists so the
    gate (config flag + this explicit stop) is already wired in, per the
    mandate's requirement to preserve live-execution gating as a hard
    requirement for later phases, without fabricating a client that
    pretends to place real orders it can't."""

    async def submit_order(self, *args, **kwargs) -> None:
        raise NotImplementedError(
            "Polymarket live order placement is not implemented. "
            "ENABLE_LIVE_POLYMARKET_EXECUTION exists as a deliberate stop, not a working path — "
            "see risk_execution/config.py's comment for what's required before this can be built."
        )


@dataclass
class SubmittedOrderRef:
    """One order this engine actually placed with Alpaca — the join key
    main.py needs to persist an OrderRow, since fills_poller.py has no
    other way to map a later polled order back to a Position/leg."""

    symbol: str
    order_id: str


@dataclass
class ExecutionResult:
    submitted: bool
    position: Position | None = None
    reason: str = ""
    submitted_orders: list[SubmittedOrderRef] = field(default_factory=list)
    # True when `submitted` legs are a strict subset of the intended spread
    # — i.e. a real, naked, unhedged position now exists on the broker
    # account because one leg failed after another already went through.
    # See _execute_equity's docstring: this is not hypothetical, it was
    # observed live (a GS leg filled while its paired C leg was rejected).
    partial: bool = False


class ExecutionEngine:
    def __init__(
        self,
        alpaca_client: AlpacaExecutionClient,
        polymarket_client: PolymarketExecutionClient | None = None,
    ):
        self._alpaca = alpaca_client
        self._polymarket = polymarket_client or PolymarketExecutionClient()

    async def execute(self, signal: Signal, decision: RiskDecision) -> ExecutionResult:
        if not decision.approved or decision.sizing is None:
            return ExecutionResult(submitted=False, reason=decision.reason or "risk decision not approved")

        asset_class = signal.legs[0].instrument.asset_class
        if asset_class == "equity":
            return await self._execute_equity(signal, decision)
        return await self._execute_prediction_market(signal, decision)

    async def _execute_equity(self, signal: Signal, decision: RiskDecision) -> ExecutionResult:
        """**Both findings below came from a real live run, not a code
        review** — see execution.py's git history / README's Phase 7 gap
        entry for the actual failed order that exposed each one.

        1. **Short-leg quantities are floored to whole shares.** Alpaca
           rejects fractional quantities on any order that would open or
           extend a short position ("fractional orders cannot be sold
           short", error code 42210000) — confirmed against the real API.
           Fractional buys, and fractional sells that only reduce an
           existing long, are unaffected and stay exactly as sized.
        2. **Does not bail on the first failed leg.** An earlier version
           did, on the theory that "failing before capital is committed on
           leg 2 is a clean no-op" — that reasoning was wrong: leg 1's
           order can already be filled on the broker by the time leg 2 is
           even attempted, so bailing left a real, naked, untracked
           position sitting on the account with nothing in this system's
           Postgres pointing at it. Now: every leg is attempted regardless
           of an earlier one's outcome, and whatever actually got
           submitted is returned (`ExecutionResult.partial=True` if it's
           not the full intended spread) so the caller can persist and
           track it rather than silently losing track of a real order.
        """
        sizing: EquitySizingDecision = decision.sizing
        share_counts = [
            float(math.floor(shares)) if leg.direction == Direction.SHORT else shares
            for leg, shares in zip(signal.legs, [sizing.shares_y, sizing.shares_x])
        ]
        # RiskGate already rounds the short leg and rejects a pair that
        # can't be hedged. Checked again here, before any order goes out,
        # because sending the other leg alone would be a naked position.
        if any(shares <= 0 for shares in share_counts):
            return ExecutionResult(submitted=False, reason="a leg rounds to zero shares, so no order was sent for either leg")

        legs: list[PositionLeg] = []
        submitted_orders: list[SubmittedOrderRef] = []
        any_leg_failed = False
        for leg, shares in zip(signal.legs, share_counts):
            side = "buy" if leg.direction == Direction.LONG else "sell"
            order = await self._alpaca.submit_order(symbol=leg.instrument.symbol, qty=abs(shares), side=side)
            if order is None:
                logger.error(
                    "order submission failed for %s — any other leg already submitted this call is now a real position; "
                    "it will still be persisted and tracked (see ExecutionResult.partial), not dropped",
                    leg.instrument.symbol,
                )
                any_leg_failed = True
                continue
            submitted_orders.append(SubmittedOrderRef(symbol=leg.instrument.symbol, order_id=order["id"]))

            signed_qty = Decimal(str(shares)) if leg.direction == Direction.LONG else -Decimal(str(shares))
            legs.append(
                PositionLeg(
                    instrument=leg.instrument,
                    quantity=signed_qty,
                    # Alpaca's order-ack response doesn't carry a fill
                    # price — Phase 7's fills_poller.py updates this once
                    # the order actually fills, via the OrderRow main.py
                    # persists from `submitted_orders` below. 0 here is an
                    # explicit "not filled yet" placeholder, not a real
                    # price — see fills_poller.py for the in-between-state
                    # handling.
                    entry_price=Decimal("0"),
                )
            )

        if not legs:
            return ExecutionResult(submitted=False, reason="no legs submitted successfully")

        position = Position(
            position_id=uuid4(),
            strategy_id=signal.strategy_id,
            linked_signal_ids=[signal.signal_id],
            legs=legs,
            status=PositionStatus.OPEN,
            opened_at=datetime.now(timezone.utc),
            sizing_method="kelly_fraction_vol_scaled",
            risk_checks_passed=decision.risk_checks_passed,
        )
        reason = "PARTIAL ENTRY — not every leg was submitted; this is a real, naked position requiring manual review" if any_leg_failed else ""
        return ExecutionResult(submitted=True, position=position, submitted_orders=submitted_orders, reason=reason, partial=any_leg_failed)

    async def close_position(self, legs: list[dict]) -> ExecutionResult:
        """Flattens an existing OPEN position — the counterpart to
        `_execute_equity` for a `Direction.FLAT` signal (Phase 7). Unlike
        entering, the size to close comes from the position's own current
        signed quantity (`legs`, read from PositionRow by the caller), not
        from the incoming signal — a FLAT signal only says "close this,"
        it carries no size.

        `legs`: [{"symbol": str, "quantity": Decimal}, ...] — signed,
        matching PositionLeg.quantity's convention (+long, -short); the
        closing order is submitted on the opposite side.

        **Deliberately does NOT bail on the first failed leg**, unlike
        `_execute_equity`. Entering can safely bail early — failing before
        any capital is committed on leg 2 is a clean no-op. Closing is
        different: by the time leg 1's order is in flight, capital is
        already committed on both legs of the *existing* position, so
        stopping after leg 1's close order succeeds and skipping leg 2
        would leave a lopsided, worse position than either fully open or
        fully closed. Attempts every leg regardless, and reports exactly
        which orders actually went through so the caller can see a partial
        close for what it is."""
        submitted_orders: list[SubmittedOrderRef] = []
        for leg in legs:
            symbol = leg["symbol"]
            quantity = leg["quantity"]
            if quantity == 0:
                continue
            side = "sell" if quantity > 0 else "buy"  # opposite of the open position's sign
            order = await self._alpaca.submit_order(symbol=symbol, qty=abs(float(quantity)), side=side)
            if order is None:
                logger.error("close order submission failed for %s — position may end up partially closed", symbol)
                continue
            submitted_orders.append(SubmittedOrderRef(symbol=symbol, order_id=order["id"]))

        if not submitted_orders:
            return ExecutionResult(submitted=False, reason="no close orders submitted (all legs failed or zero quantity)")
        return ExecutionResult(submitted=True, submitted_orders=submitted_orders)

    async def _execute_prediction_market(self, signal: Signal, decision: RiskDecision) -> ExecutionResult:
        logger.info(
            "prediction-market signal approved but not submitted anywhere "
            "(no live Polymarket execution client, no Polymarket paper-trading endpoint) — logging only",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id)},
        )
        return ExecutionResult(submitted=False, reason="polymarket execution not implemented — approved decision logged only")
