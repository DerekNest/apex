"""fills_poller.py — Phase 7's REST-based fills tracking.

**Why REST polling, not Alpaca's trade-updates WebSocket stream.** Alpaca's
own docs describe `wss://paper-api.alpaca.markets/stream` (auth, then
`listen` on `"trade_updates"`) as "the recommended method for maintaining
order state," and it exists on paper accounts too — verified against
Alpaca's real current docs, not assumed. Not used here, for three reasons
specific to this codebase, not a rejection of Alpaca's general advice:

1. `StatArbStrategy` — the only strategy that reaches LIVE today — only
   evaluates once daily by design (see that module's own docstring), so
   sub-second fill latency has no value yet.
2. Every existing client in this repo (`equities-ingest`,
   `AlpacaExecutionClient` itself) is a plain `aiohttp` request/backoff
   loop reusing `common/ratelimit.py`. A raw WebSocket client (binary
   frames, a persistent auth'd connection, its own reconnect state
   machine) would be genuinely new infrastructure for a benefit this
   phase's actual strategy cadence can't use yet.
3. The WebSocket stream's reconnect/replay semantics aren't documented —
   a disconnect would need REST-based reconciliation as a fallback
   anyway, which means REST alone already covers the requirement without
   needing a second mechanism on top of it.

**Granularity**: one `FillRow` per Alpaca order's *terminal* state
(`filled_qty`/`filled_avg_price` once `status == "filled"`), not one row
per individual partial-fill event the way the WebSocket stream would
deliver them. Partially-filled orders are left pending until they reach a
terminal status — for the market/day-TIF orders this system submits in a
paper account, that's expected to resolve same-session; genuinely stuck
partial fills would just stay pending indefinitely, which is a known,
explicit limitation of this simplification, not a silent one.

**What this polls**: every `OrderRow` this system has ever submitted that
hasn't reached a terminal state yet (`resolved_at IS NULL`) — persisted in
Postgres, not in-memory, so a process restart doesn't lose track of
anything mid-flight.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from .alpaca_execution_client import AlpacaExecutionClient
from .models import FillRow, OrderRow, PositionRow
from .risk_gate import RiskGate

logger = logging.getLogger(__name__)

DEAD_STATUSES = {"canceled", "expired", "rejected"}

# strategy_id, pair_name, realized_pnl, closed_notional — fed to
# EquityTrailingStats/DecayMonitor once a position actually closes.
# `closed_notional` is included alongside raw `realized_pnl` because the
# two trailing-stats consumers need different units: EquityStatsTracker
# uses raw $ pnl directly (spread_kelly_size's win/loss ratio is unit-
# agnostic), but DecayMonitor's Sharpe computation needs a normalized
# per-trade *return* (pnl / notional), not a mix of raw dollar amounts
# across differently-sized trades — main.py's callback is what does that
# division, not fills_poller.py, since notional-to-return normalization
# is a stats-consumer concern, not a position-closing one. Optional
# entirely: fills_poller.py only needs to close the Position correctly on
# its own; feeding trailing stats is hooked in via this callback rather
# than fills_poller importing equity_stats.py/DecayMonitor directly.
RealizedTradeCallback = Callable[[str, str, float, float], Awaitable[None]]

# strategy_id, pair_name — an entry whose orders all died without a fill.
# Separate from RealizedTradeCallback because it is not a trade and must
# not count towards a pair's win/loss history.
EntryVoidedCallback = Callable[[str, str], Awaitable[None]]


async def _pending_orders(session) -> list[OrderRow]:
    result = await session.execute(select(OrderRow).where(OrderRow.resolved_at.is_(None)))
    return result.scalars().all()


async def _upsert_fill(session, order: OrderRow, alpaca_order: dict) -> None:
    side = alpaca_order["side"]
    filled_qty = Decimal(str(alpaca_order["filled_qty"]))
    signed_qty = filled_qty if side == "buy" else -filled_qty
    price = Decimal(str(alpaca_order["filled_avg_price"]))

    stmt = (
        pg_insert(FillRow)
        .values(
            broker_order_id=order.order_id,
            position_id=order.position_id,
            symbol=order.symbol,
            venue="alpaca",
            quantity=signed_qty,
            price=price,
        )
        .on_conflict_do_nothing(index_elements=["broker_order_id"])
    )
    await session.execute(stmt)


async def _update_leg_entry_price(session, position_id, symbol: str, price: Decimal) -> None:
    position_row = await session.get(PositionRow, position_id)
    if position_row is None:
        logger.error("fill observed for unknown position_id=%s symbol=%s — skipping leg update", position_id, symbol)
        return
    # Building a genuinely new list (with a new dict for the changed leg),
    # not mutating in place — `position_row.legs` is a plain JSON column,
    # so reassigning it to the SAME list object it already was (as an
    # in-place mutation followed by `position_row.legs = legs` would do)
    # doesn't change its identity, and SQLAlchemy's dirty-checking doesn't
    # notice a "change" that never produced a new object. Confirmed via a
    # real test failure, not a hypothetical — the in-place version left
    # entry_price silently un-persisted.
    new_legs = []
    for leg in position_row.legs:
        if leg["instrument"]["symbol"] == symbol:
            leg = {**leg, "entry_price": str(price)}
        new_legs.append(leg)
    position_row.legs = new_legs


async def _maybe_close_position(session, risk_gate: RiskGate, position_id) -> tuple[str, str, Decimal, Decimal] | None:
    """If every "close"-intent OrderRow for this position now has a
    matching FillRow, realizes PnL and marks the Position CLOSED. Returns
    (strategy_id, pair_name, realized_pnl, closed_notional) for the caller
    to feed into trailing-stats tracking, or None if the position isn't
    fully closed yet (e.g. only one of two legs has filled its close order
    so far)."""
    close_orders_result = await session.execute(
        select(OrderRow).where(OrderRow.position_id == position_id, OrderRow.intent == "close")
    )
    close_orders = close_orders_result.scalars().all()
    if not close_orders or any(o.resolved_at is None for o in close_orders):
        return None  # still waiting on at least one leg's close fill

    fills_result = await session.execute(
        select(FillRow).where(FillRow.position_id == position_id, FillRow.broker_order_id.in_([o.order_id for o in close_orders]))
    )
    exit_fills_by_symbol = {f.symbol: f for f in fills_result.scalars().all()}

    position_row = await session.get(PositionRow, position_id)
    if position_row is None:
        return None

    realized_pnl = Decimal("0")
    closed_notional = Decimal("0")
    for leg in position_row.legs:
        symbol = leg["instrument"]["symbol"]
        entry_qty = Decimal(leg["quantity"])
        entry_price = Decimal(leg["entry_price"])
        exit_fill = exit_fills_by_symbol.get(symbol)
        if exit_fill is None:
            # A dead (canceled/rejected) close order with no fill — the
            # position can't be marked closed on this leg's basis. Bail
            # rather than realize PnL against a leg that never actually
            # exited; left open for manual reconciliation, logged loudly.
            logger.error("close order for %s (position %s) resolved without a fill — leaving position open for manual review", symbol, position_id)
            return None
        realized_pnl += entry_qty * (exit_fill.price - entry_price)
        closed_notional += abs(entry_qty) * entry_price

    tickers = [leg["instrument"]["symbol"] for leg in position_row.legs]
    risk_gate.record_position_closed(tickers, float(closed_notional), position_id=str(position_id))

    position_row.status = "closed"
    position_row.closed_at = datetime.now(timezone.utc)
    position_row.realized_pnl = realized_pnl
    position_row.unrealized_pnl = Decimal("0")

    pair_name = "/".join(tickers)
    return position_row.strategy_id, pair_name, realized_pnl, closed_notional


async def _maybe_void_entry(session, risk_gate: RiskGate, position_id) -> tuple[str, str] | None:
    """If every entry order for this position died without a single fill,
    the position never existed. Marks it closed with zero PnL, releases
    its exposure, and returns (strategy_id, pair_name). Left open instead,
    the strategy would believe it holds the pair and eventually send
    "closing" orders that open a new position in the opposite direction."""
    entry_orders = (
        (await session.execute(select(OrderRow).where(OrderRow.position_id == position_id, OrderRow.intent == "open"))).scalars().all()
    )
    if any(o.resolved_at is None for o in entry_orders):
        return None
    any_fill = (await session.execute(select(FillRow).where(FillRow.position_id == position_id))).scalars().first()
    if any_fill is not None:
        logger.error("position %s has one filled leg and one dead entry order: it is unhedged and needs manual review", position_id)
        return None

    position_row = await session.get(PositionRow, position_id)
    if position_row is None or position_row.status != "open":
        return None
    tickers = [leg["instrument"]["symbol"] for leg in position_row.legs]
    risk_gate.record_position_closed(tickers, 0.0, position_id=str(position_id))
    position_row.status = "closed"
    position_row.closed_at = datetime.now(timezone.utc)
    return position_row.strategy_id, "/".join(tickers)


async def _poll_one_order(
    order: OrderRow,
    alpaca_client: AlpacaExecutionClient,
    session_factory: async_sessionmaker,
    risk_gate: RiskGate,
    on_realized_trade: RealizedTradeCallback | None,
    on_entry_voided: EntryVoidedCallback | None = None,
) -> None:
    alpaca_order = await alpaca_client.get_order(order.order_id)
    if alpaca_order is None:
        return  # transient failure — request_with_backoff already retried; try again next poll
    status = alpaca_order.get("status")

    if status in DEAD_STATUSES:
        partially_filled = Decimal(str(alpaca_order.get("filled_qty") or 0)) > 0
        voided = None
        async with session_factory() as session:
            row = await session.get(OrderRow, order.order_id)
            row.resolved_at = datetime.now(timezone.utc)
            if order.intent == "open":
                if partially_filled:
                    await _upsert_fill(session, order, alpaca_order)
                await session.flush()
                voided = await _maybe_void_entry(session, risk_gate, order.position_id)
            await session.commit()
        logger.info("order %s (%s) reached dead status %s (partially filled: %s)", order.order_id, order.symbol, status, partially_filled)
        if voided is not None and on_entry_voided is not None:
            await on_entry_voided(*voided)
        return

    if status != "filled":
        return  # still working (new/accepted/partially_filled/...) — leave pending

    async with session_factory() as session:
        await _upsert_fill(session, order, alpaca_order)
        row = await session.get(OrderRow, order.order_id)
        row.resolved_at = datetime.now(timezone.utc)

        if order.intent == "open":
            await _update_leg_entry_price(session, order.position_id, order.symbol, Decimal(str(alpaca_order["filled_avg_price"])))
            await session.commit()
            logger.info("entry fill recorded", extra={"order_id": order.order_id, "symbol": order.symbol})
        else:
            closed = await _maybe_close_position(session, risk_gate, order.position_id)
            await session.commit()
            logger.info("close fill recorded", extra={"order_id": order.order_id, "symbol": order.symbol})
            if closed is not None:
                strategy_id, pair_name, pnl, notional = closed
                # After the commit: if that fails, this order is polled again
                # and the PnL would count twice.
                risk_gate.record_realized_pnl(float(pnl))
                if on_realized_trade is not None:
                    await on_realized_trade(strategy_id, pair_name, float(pnl), float(notional))


async def poll_once(
    alpaca_client: AlpacaExecutionClient,
    session_factory: async_sessionmaker,
    risk_gate: RiskGate,
    on_realized_trade: RealizedTradeCallback | None = None,
    on_entry_voided: EntryVoidedCallback | None = None,
) -> None:
    async with session_factory() as session:
        pending = await _pending_orders(session)

    for order in pending:
        try:
            await _poll_one_order(order, alpaca_client, session_factory, risk_gate, on_realized_trade, on_entry_voided)
        except Exception:
            # One malformed/unexpected Alpaca response must not take down
            # the whole poll pass — every other pending order still needs
            # its turn, and this order gets retried next poll (resolved_at
            # was never set, since the exception aborted before that
            # commit) rather than silently dropped.
            logger.exception("failed processing order %s (%s) — will retry next poll", order.order_id, order.symbol)


async def poll_loop(
    alpaca_client: AlpacaExecutionClient,
    session_factory: async_sessionmaker,
    risk_gate: RiskGate,
    interval_s: float,
    stop_event,
    on_realized_trade: RealizedTradeCallback | None = None,
    on_entry_voided: EntryVoidedCallback | None = None,
) -> None:
    while not stop_event.is_set():
        try:
            await poll_once(alpaca_client, session_factory, risk_gate, on_realized_trade, on_entry_voided)
        except Exception:
            logger.exception("fills poll pass failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass
