"""risk-execution main — the second half of the end-to-end wiring.
Consumes the `signals` stream `signal_service/main.py` publishes onto and
runs ARCHITECTURE.md §1.4's real pipeline:

1. Durably record the signal (`signal_store.record_signal`) — idempotent,
   so a bus redelivery is a no-op rather than a second evaluation.
2. Look up the emitting strategy's current status from Validation's
   registry (not trusting anything on the signal itself).
3. `RiskGate.evaluate_signal` — sizing + portfolio/correlated/drawdown
   checks, gated on that status.
4. If approved, `ExecutionEngine.execute` — places the paper order (or,
   for prediction markets, logs the approved-but-unimplemented decision;
   see execution.py).
5. If an order was actually submitted, persist the resulting `Position`.

**Phase 7 additions**, closing the fills/PnL gap flagged since Phase 4:
a `Direction.FLAT` signal (statarb.py's real entry/exit/stop state
machine emits these — StatArb is not entry-only) routes to
`_handle_close_signal` instead of RiskGate sizing, looks up the matching
OPEN `Position` by strategy_id + instrument set, and submits opposite-side
orders to flatten it via `ExecutionEngine.close_position`. Neither an
entry nor a close order's `entry_price`/PnL is known synchronously —
`fills_poller.py` runs concurrently (`poll_loop`, below), polling Alpaca
for the terminal state of every order this service has submitted, and:
populates real `PositionLeg.entry_price` once an entry order fills;
realizes PnL and marks a `Position` CLOSED once every leg of a close has
filled; feeds the realized trade into `EquityStatsTracker` (this signal's
pair-level Kelly `win_rate`/`avg_win`/`avg_loss` inputs) and
`DecayMonitor` (the strategy-level Sharpe tripwire from Phase 3, wired to
a real fills feed for the first time). See fills_poller.py's own
docstring for why REST polling was chosen over Alpaca's trade-updates
WebSocket stream.

**What will actually happen if you run this today, and why.** Every
strategy starts at CANDIDATE (validation/main.py registers them; run
`validation.run_statarb_walk_forward` — Phase 6 — to actually promote
`statarb` to LIVE against real backfilled data). RiskGate's very first
check rejects anything that isn't LIVE. Even for an already-LIVE equity
strategy, `RiskGate` now looks up real `equity_stats` from
`EquityStatsTracker` instead of a hardcoded None — but a *pair* with no
realized trade history yet (every pair, until this system has actually
closed `min_trades` round-trips on it) still gets `None` back. RiskGate
then gives it a small fixed bootstrap size rather than rejecting it
(rejecting was a deadlock: no trades without stats, no stats without
trades). Each opened position is also recorded in Redis
(common/position_state.py) so the strategy can see whether its entry
actually went through, and cleared again when the position closes.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

import redis.asyncio as redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from common import position_state
from common.bus import EventBus
from common.contracts import MarketEvent, MarketEventType
from common.db import make_engine, make_session_factory
from common.execution_contracts import Position
from common.kelly_sizing import EquitySizingDecision
from common.logging import configure_logging
from common.signal_contracts import Direction, Signal
from validation.decay_monitor import DecayMonitor
from validation.registry import StrategyRegistry

from .alpaca_execution_client import AlpacaExecutionClient
from .config import RiskExecutionSettings, resolve_alpaca_base_url
from .correlated_groups import build_correlated_group_limits
from .equity_stats import EquityStatsTracker
from .execution import ExecutionEngine
from .fills_poller import poll_loop
from .models import OrderRow, PositionRow, RiskLimitRow, SignalRow
from .risk_gate import RiskGate
from .signal_store import record_signal

SOURCE = "risk-execution"
MARKET_EVENT_STREAM = "market-events"
SIGNALS_STREAM = "signals"
SIGNALS_GROUP = "risk-execution"
PRICE_FEED_GROUP = "risk-execution-prices"
PORTFOLIO_LIMIT_ID = "portfolio_max_exposure"

logger = logging.getLogger(__name__)


async def _feed_price_cache(price_cache: dict[str, float], entry_id: str, data: dict) -> None:
    event = MarketEvent.model_validate(data)
    if event.event_type != MarketEventType.EQUITY_QUOTE:
        return
    bid, ask = event.payload.get("bid"), event.payload.get("ask")
    if bid and ask:
        price_cache[event.symbol] = (bid + ask) / 2.0


def _position_to_row(position: Position) -> PositionRow:
    return PositionRow(
        position_id=position.position_id,
        strategy_id=position.strategy_id,
        linked_signal_ids=[str(sid) for sid in position.linked_signal_ids],
        legs=[leg.model_dump(mode="json") for leg in position.legs],
        status=position.status.value,
        opened_at=position.opened_at,
        closed_at=position.closed_at,
        realized_pnl=position.realized_pnl,
        unrealized_pnl=position.unrealized_pnl,
        sizing_method=position.sizing_method,
        risk_checks_passed=position.risk_checks_passed,
    )


async def _upsert_risk_limit(session, limit_id: str, scope: str, scope_key: str, limit_type: str, threshold: Decimal, utilization: Decimal, breach_action: str) -> None:
    stmt = (
        pg_insert(RiskLimitRow)
        .values(
            limit_id=limit_id,
            scope=scope,
            scope_key=scope_key,
            limit_type=limit_type,
            threshold=threshold,
            current_utilization=utilization,
            breach_action=breach_action,
        )
        .on_conflict_do_update(
            index_elements=["limit_id"],
            set_={"current_utilization": utilization, "threshold": threshold},
        )
    )
    await session.execute(stmt)


async def _sync_risk_limits(session_factory, risk_gate: RiskGate, correlated_limits: list) -> None:
    async with session_factory() as session:
        for limit in correlated_limits:
            utilization = risk_gate.correlated_tracker.current_utilization(limit.scope_key)
            await _upsert_risk_limit(
                session,
                limit.limit_id,
                limit.scope.value,
                limit.scope_key,
                limit.limit_type.value,
                Decimal(str(limit.threshold)),
                Decimal(str(utilization)),
                limit.breach_action.value,
            )
        await _upsert_risk_limit(
            session,
            PORTFOLIO_LIMIT_ID,
            "portfolio",
            "portfolio",
            "max_exposure",
            Decimal(str(risk_gate.equity * risk_gate.portfolio_max_exposure_pct)),
            Decimal(str(risk_gate.current_exposure)),
            "block",
        )
        await session.commit()


async def _find_open_position(session, strategy_id: str, symbols: list[str]) -> PositionRow | None:
    """Looks up the OPEN position (if any) this strategy currently holds
    for exactly this set of instruments — the join a FLAT/close signal
    needs, since it carries no position_id of its own, only direction.
    Filtered in Python rather than a JSON-containment query: each strategy
    holds at most a handful of open positions at once (statarb.py's own
    per-pair state machine guarantees at most one open position per pair),
    so this is simpler than JSON querying for no real cost."""
    result = await session.execute(select(PositionRow).where(PositionRow.strategy_id == strategy_id, PositionRow.status == "open"))
    symbol_set = set(symbols)
    for row in result.scalars().all():
        row_symbols = {leg["instrument"]["symbol"] for leg in row.legs}
        if row_symbols == symbol_set:
            return row
    return None


async def _handle_close_signal(session_factory, execution_engine: ExecutionEngine, signal: Signal) -> None:
    symbols = [leg.instrument.symbol for leg in signal.legs]
    async with session_factory() as session:
        position_row = await _find_open_position(session, signal.strategy_id, symbols)

    if position_row is None:
        # Not an error: e.g. the strategy's very first evaluation of a pair
        # could in principle emit a close from a fresh in-memory state, or
        # this process restarted and re-consumed an already-fully-closed
        # signal. Logged, not silently dropped.
        logger.info(
            "close signal for %s but no matching open position found — no-op",
            symbols,
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id)},
        )
        return

    legs = [{"symbol": leg["instrument"]["symbol"], "quantity": Decimal(leg["quantity"])} for leg in position_row.legs]
    result = await execution_engine.close_position(legs)
    if not result.submitted:
        logger.info(
            "close signal approved but no orders submitted",
            extra={"strategy_id": signal.strategy_id, "position_id": str(position_row.position_id), "reason": result.reason},
        )
        return

    async with session_factory() as session:
        for ref in result.submitted_orders:
            session.add(OrderRow(order_id=ref.order_id, position_id=position_row.position_id, symbol=ref.symbol, intent="close"))
        await session.commit()
    logger.info(
        "close orders submitted — position remains open until fills_poller observes the closing fills",
        extra={"strategy_id": signal.strategy_id, "position_id": str(position_row.position_id), "n_orders": len(result.submitted_orders)},
    )


async def _handle_signal(
    session_factory,
    registry: StrategyRegistry,
    risk_gate: RiskGate,
    execution_engine: ExecutionEngine,
    price_cache: dict[str, float],
    correlated_limits: list,
    entry_id: str,
    data: dict,
    equity_stats_tracker: EquityStatsTracker | None = None,
    position_state_redis=None,
) -> None:
    signal = Signal.model_validate(data)

    async with session_factory() as session:
        is_new = await record_signal(session, signal)
    if not is_new:
        logger.debug("duplicate signal — bus redelivery, skipping re-evaluation", extra={"signal_id": str(signal.signal_id)})
        return

    if signal.legs and all(leg.direction == Direction.FLAT for leg in signal.legs):
        await _handle_close_signal(session_factory, execution_engine, signal)
        return

    async with session_factory() as session:
        already_open = await _find_open_position(session, signal.strategy_id, [leg.instrument.symbol for leg in signal.legs])
    if already_open is not None:
        # The strategy normally knows this from common/position_state.py.
        # Postgres is the durable record, so it gets the last word if Redis
        # was unreachable or lost its data.
        logger.warning(
            "entry signal rejected: this strategy already holds the pair",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id), "position_id": str(already_open.position_id)},
        )
        return

    status = await registry.get_status(signal.strategy_id)

    price_y = None
    price_x = None
    equity_stats = None
    if signal.legs and signal.legs[0].instrument.asset_class == "equity":
        price_y = price_cache.get(signal.legs[0].instrument.symbol)
        if len(signal.legs) > 1:
            price_x = price_cache.get(signal.legs[1].instrument.symbol)
        if equity_stats_tracker is not None:
            pair_name = "/".join(leg.instrument.symbol for leg in signal.legs)
            equity_stats = await equity_stats_tracker.current_stats(pair_name)

    decision = risk_gate.evaluate_signal(signal, status, equity_stats=equity_stats, price_y=price_y, price_x=price_x)

    if not decision.approved:
        logger.info(
            "signal rejected",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id), "reason": decision.reason},
        )
        return

    result = await execution_engine.execute(signal, decision)
    if not result.submitted:
        logger.info(
            "signal approved but not submitted",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id), "reason": result.reason},
        )
        return

    pair = _entry_pair([leg.model_dump(mode="json") for leg in signal.legs])
    if position_state_redis is not None and pair is not None:
        # Tell the strategy the position really exists (see
        # common/position_state.py). Keyed by the INTENDED pair even on a
        # partial entry: a naked leg should keep the strategy from opening
        # the same pair again until a human has dealt with it. Written
        # before Postgres, so that fills_poller can only ever clear it
        # after it has been set.
        pair_name, direction, hedge_ratio = pair
        await position_state.record_open(
            position_state_redis, signal.strategy_id, pair_name, direction, result.position.opened_at.date(), hedge_ratio
        )

    if result.partial:
        # A real, naked, unhedged position now exists on the broker
        # account — see execution.py's _execute_equity docstring for why
        # this is tracked and persisted rather than dropped, but it still
        # needs a human to notice and decide whether to unwind it. ERROR,
        # not INFO, specifically so this doesn't blend into routine logs.
        logger.error(
            "PARTIAL ENTRY — not every intended leg was submitted, remaining leg(s) are a real naked position",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id), "position_id": str(result.position.position_id)},
        )

    # Tickers/notional tracked against the ACTUAL persisted legs, not the
    # signal's intended legs — a partial entry must not have RiskGate
    # believe it opened exposure on a leg that was never actually
    # submitted (that would double-count when the real leg is eventually
    # opened or corrected).
    tickers = [leg.instrument.symbol for leg in result.position.legs]
    if isinstance(decision.sizing, EquitySizingDecision):
        leg_notionals = zip(signal.legs, [decision.sizing.notional_y, decision.sizing.notional_x])
        notional = sum(n for leg, n in leg_notionals if leg.instrument.symbol in tickers)
    else:
        notional = decision.sizing.position_size_usd
    risk_gate.record_position_opened(tickers, notional, position_id=str(result.position.position_id))

    async with session_factory() as session:
        session.add(_position_to_row(result.position))
        # Explicit flush before adding OrderRow: position_id is a raw FK
        # column, not a mapped ORM relationship (same situation as
        # validation/registry.py's record_validation_result, see that
        # module's comment), so SQLAlchemy's unit-of-work has no
        # dependency info telling it positions must be inserted before
        # orders. Without this, it can batch the orders INSERT ahead of
        # the positions INSERT and Postgres rejects it as a dangling FK —
        # confirmed live: every unit test's fake execution engine left
        # `submitted_orders` empty, so this path was never actually
        # exercised until it ran against the real ExecutionEngine.
        await session.flush()
        for ref in result.submitted_orders:
            session.add(OrderRow(order_id=ref.order_id, position_id=result.position.position_id, symbol=ref.symbol, intent="open"))
        await session.commit()

    await _sync_risk_limits(session_factory, risk_gate, correlated_limits)
    logger.info("position opened", extra={"strategy_id": signal.strategy_id, "position_id": str(result.position.position_id)})


def _entry_pair(signal_legs: list[dict]) -> tuple[str, int, float | None] | None:
    """(pair_name, direction, hedge_ratio) for a two-leg equity entry, in
    the shape common/position_state.py records, or None for anything else."""
    if len(signal_legs) != 2 or signal_legs[0]["instrument"]["asset_class"] != "equity":
        return None
    leg_y, leg_x = signal_legs
    pair_name = f'{leg_y["instrument"]["symbol"]}/{leg_x["instrument"]["symbol"]}'
    return pair_name, 1 if leg_y["direction"] == Direction.LONG.value else -1, leg_x.get("weight")


async def _restore_open_positions(session_factory, risk_gate: RiskGate, position_state_redis) -> int:
    """Rebuild what lives outside Postgres from the open positions in it.

    RiskGate's exposure and per-ticker counts are in memory, so without
    this a restart would hand the strategies a fresh exposure cap while
    the old positions are still open. The Redis position state is
    rewritten too, in case Redis lost its data. A position whose entry has
    not filled yet has no price and counts as zero notional."""
    async with session_factory() as session:
        rows = (await session.execute(select(PositionRow).where(PositionRow.status == "open"))).scalars().all()
        for row in rows:
            tickers = [leg["instrument"]["symbol"] for leg in row.legs]
            notional = sum(abs(Decimal(leg["quantity"])) * Decimal(leg["entry_price"]) for leg in row.legs)
            risk_gate.record_position_opened(tickers, float(notional), position_id=str(row.position_id))

            entry_signal = await session.get(SignalRow, UUID(row.linked_signal_ids[0])) if row.linked_signal_ids else None
            pair = _entry_pair(entry_signal.legs) if entry_signal is not None else None
            if pair is not None:
                pair_name, direction, hedge_ratio = pair
                await position_state.record_open(
                    position_state_redis, row.strategy_id, pair_name, direction, row.opened_at.date(), hedge_ratio
                )
    return len(rows)


async def _restore_equity(session_factory, risk_gate: RiskGate) -> None:
    """Replays the results of all closed positions, in the order they closed.
    RiskGate starts from the configured capital, so without this a restart
    would forget every loss, the peak, and a drawdown halt."""
    async with session_factory() as session:
        closed = select(PositionRow.realized_pnl).where(PositionRow.status == "closed").order_by(PositionRow.closed_at)
        for pnl in (await session.execute(closed)).scalars():
            risk_gate.record_realized_pnl(float(pnl))


async def run(settings: RiskExecutionSettings) -> None:
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    bus = EventBus(redis_client)

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    registry = StrategyRegistry(session_factory, discord_webhook_url=settings.discord_webhook_url)

    correlated_limits = build_correlated_group_limits()
    risk_gate = RiskGate(
        equity=settings.capital,
        risk_per_trade=settings.risk_per_trade,
        kelly_fraction=settings.kelly_fraction,
        dd_soft_limit=settings.max_drawdown * 0.5,
        dd_hard_limit=settings.max_drawdown,
        portfolio_max_exposure_pct=settings.portfolio_max_exposure_pct,
        bootstrap_notional_pct=settings.bootstrap_notional_pct,
    )
    n_restored = await _restore_open_positions(session_factory, risk_gate, redis_client)
    await _restore_equity(session_factory, risk_gate)
    logger.info("restored %d open positions and equity of $%.2f from Postgres", n_restored, risk_gate.equity)
    await _sync_risk_limits(session_factory, risk_gate, correlated_limits)

    price_cache: dict[str, float] = {}
    equity_stats_tracker = EquityStatsTracker(redis_client)
    decay_monitor = DecayMonitor(redis_client)

    async def _on_realized_trade(strategy_id: str, pair_name: str, pnl: float, notional: float) -> None:
        await equity_stats_tracker.record_trade(pair_name, pnl)
        await position_state.record_closed(redis_client, strategy_id, pair_name)
        # notional=0 shouldn't happen (a closed leg always has a nonzero
        # entry_price*quantity), but guards against a divide-by-zero
        # rather than trusting that invariant blindly.
        if notional > 0:
            await decay_monitor.record_return(strategy_id, pnl / notional)
        # fills_poller.py already called risk_gate.record_position_closed
        # (releasing the exposure) before this callback fires — sync that
        # release into risk_limits' utilization snapshot the same way an
        # open does, so the dashboard doesn't show stale exposure until
        # the next unrelated signal happens to trigger a sync.
        await _sync_risk_limits(session_factory, risk_gate, correlated_limits)
        logger.info("realized trade", extra={"strategy_id": strategy_id, "pair_name": pair_name, "pnl": pnl, "notional": notional})

    async def _on_entry_voided(strategy_id: str, pair_name: str) -> None:
        await position_state.record_closed(redis_client, strategy_id, pair_name)
        await _sync_risk_limits(session_factory, risk_gate, correlated_limits)
        logger.warning("entry never filled, position voided", extra={"strategy_id": strategy_id, "pair_name": pair_name})

    alpaca_base_url = resolve_alpaca_base_url(settings)
    stop_event = asyncio.Event()

    async with AlpacaExecutionClient(
        settings.alpaca_api_key, settings.alpaca_api_secret, alpaca_base_url, settings.alpaca_rate_limit_per_minute
    ) as alpaca_client:
        execution_engine = ExecutionEngine(alpaca_client)

        async def _signal_handler(entry_id: str, data: dict) -> None:
            await _handle_signal(
                session_factory, registry, risk_gate, execution_engine, price_cache, correlated_limits, entry_id, data, equity_stats_tracker, redis_client
            )

        async def _price_handler(entry_id: str, data: dict) -> None:
            await _feed_price_cache(price_cache, entry_id, data)

        logger.info("risk-execution starting", extra={"capital": settings.capital, "live_equities": settings.enable_live_equities_execution})
        await asyncio.gather(
            bus.consume(SIGNALS_STREAM, SIGNALS_GROUP, "risk-execution-1", _signal_handler, stop_event=stop_event),
            bus.consume(MARKET_EVENT_STREAM, PRICE_FEED_GROUP, "risk-execution-prices-1", _price_handler, stop_event=stop_event),
            poll_loop(alpaca_client, session_factory, risk_gate, settings.fills_poll_interval_s, stop_event, _on_realized_trade, _on_entry_voided),
        )


def main() -> None:
    settings = RiskExecutionSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
