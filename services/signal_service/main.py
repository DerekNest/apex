"""signal-service main — the first piece of end-to-end wiring connecting
Ingestion to Validation to Risk & Execution.

Consumes `market-events` from the bus and dispatches each one to every
registered strategy via `StrategySupervisor` (ARCHITECTURE.md §1.2's hang-
and-exception isolation, for real now, not just under test). Any Signal a
strategy returns gets published onto a new `signals` bus stream —
`risk_execution/main.py` is the consumer on the other end.

A second, independent consumer group reads the *same* `market-events`
stream to feed the K-Means regime classifier (signal_service/regime_classifier.py),
periodically writing its current label to Redis — read by
`RegimeGatedTCNStrategy`'s worker processes (regime_reader.py) and by the
dashboard's WebSocket bridge. Two consumer groups on one stream, not two
streams: Redis Streams consumer groups already give each group its own
independent offset tracking on the same underlying data.

**What this does NOT do — read before assuming strategies will trade.**
Registering a strategy with Validation puts it at CANDIDATE, not LIVE.
Promotion to LIVE requires a real walk-forward pass to succeed
(validation/walk_forward.py), which for StatArb needs years of historical
daily bars nothing in this codebase ingests yet — equities-ingest streams
*live* quotes only. So immediately after starting this, every strategy
sits at CANDIDATE, generates signals that get recorded (risk_execution's
job) but never sized, exactly as ARCHITECTURE.md's core guarantee
("confidence is never sufficient authorization") requires. This isn't a
bug in the wiring — see services/README.md for the historical-backfill
gap that's the actual next piece of work if you want strategies to reach
LIVE for real.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date

import redis.asyncio as redis

from common.bus import EventBus
from common.contracts import MarketEvent, MarketEventType
from common.db import make_engine, make_session_factory
from common.logging import configure_logging
from common.signal_contracts import Signal
from common.tcn_pipeline import market_event_to_snapshot
from validation.registry import StrategyRegistry

from .config import SignalServiceSettings
from .regime_classifier import RegimeClassifier, publish_current_regime
from .runtime import StrategySupervisor
from .strategies.cross_market import CrossMarketStrategy
from .strategies.regime_gated_tcn import RegimeGatedTCNStrategy
from .strategies.statarb import BUFFER_MAXLEN as STATARB_SEED_BARS
from .strategies.statarb import StatArbStrategy, universe_tickers

SOURCE = "signal-service"
MARKET_EVENT_STREAM = "market-events"
SIGNALS_STREAM = "signals"
DISPATCH_GROUP = "signal-service"
REGIME_GROUP = "regime-classifier"

STRATEGY_CLASSES = (StatArbStrategy, CrossMarketStrategy, RegimeGatedTCNStrategy)

logger = logging.getLogger(__name__)


class _ErrorBudgetNotifier:
    """`StrategySupervisor.on_budget_exhausted`'s callback fires from
    inside `dispatch()`, which `_dispatch_and_publish` below runs via
    `asyncio.to_thread` — i.e. from a worker THREAD, not the event loop
    thread. Can't `await` the registry's async BENCHED call directly from
    there; `run_coroutine_threadsafe` schedules it back onto the loop that
    actually owns it."""

    def __init__(self, registry: StrategyRegistry, loop: asyncio.AbstractEventLoop):
        self._registry = registry
        self._loop = loop

    def __call__(self, strategy_id: str) -> None:
        asyncio.run_coroutine_threadsafe(
            self._registry.record_error_budget_exhausted(strategy_id, reason="signal_service error budget exhausted"),
            self._loop,
        )


async def _dispatch_and_publish(bus: EventBus, supervisor: StrategySupervisor, entry_id: str, data: dict) -> None:
    event = MarketEvent.model_validate(data)
    signals: list[Signal] = await asyncio.to_thread(supervisor.dispatch, event)
    for signal in signals:
        await bus.publish(SIGNALS_STREAM, signal)
        logger.info(
            "signal published",
            extra={"strategy_id": signal.strategy_id, "signal_id": str(signal.signal_id), "confidence": signal.confidence},
        )


async def _feed_regime_classifier(classifier: RegimeClassifier, entry_id: str, data: dict) -> None:
    event = MarketEvent.model_validate(data)
    if event.event_type != MarketEventType.PREDICTION_MARKET_SNAPSHOT:
        return
    snap = market_event_to_snapshot(event)
    if snap is not None:
        classifier.ingest(event.symbol, snap)


async def _regime_publish_loop(
    redis_client: "redis.Redis", classifier: RegimeClassifier, interval_s: float, stop_event: asyncio.Event
) -> None:
    while not stop_event.is_set():
        try:
            await publish_current_regime(redis_client, classifier)
        except Exception:
            logger.exception("regime publish failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass


async def _load_seed_closes(session_factory) -> dict[str, list[tuple[date, float]]]:
    """Stored daily closes for StatArb's universe, handed to the strategy
    worker as plain picklable data. Without them the strategy needs
    `zscore_window` live trading days before its first decision. A missing
    table or an unreachable database is not fatal — the strategy just
    starts unseeded, as it always did — but it is logged loudly, because
    it also means the hedge ratio will be fit on live ticks only.

    Run `ingestion.equities.backfill --incremental` before starting this
    service: any trading day missing between the last stored bar and
    today is simply absent from the series."""
    from validation.bars_loader import load_prices

    try:
        prices = await load_prices(session_factory, universe_tickers())
    except Exception:
        logger.warning("could not load daily_bars to seed StatArb — starting unseeded", exc_info=True)
        return {}
    if prices.empty:
        logger.warning("daily_bars has no aligned history for the StatArb universe — starting unseeded (run backfill.py)")
        return {}

    prices = prices.tail(STATARB_SEED_BARS)
    logger.info("seeding StatArb with %d daily bars x %d symbols (through %s)", len(prices), len(prices.columns), prices.index[-1].date())
    return {symbol: [(ts.date(), float(px)) for ts, px in prices[symbol].items()] for symbol in prices.columns}


async def run(settings: SignalServiceSettings) -> None:
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    bus = EventBus(redis_client)

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    registry = StrategyRegistry(session_factory, discord_webhook_url=settings.discord_webhook_url)

    supervisor = StrategySupervisor(timeout_s=settings.dispatch_timeout_s, error_budget_threshold=settings.error_budget_threshold)
    supervisor.register(StatArbStrategy, seed_closes=await _load_seed_closes(session_factory), redis_url=settings.redis_url)
    supervisor.register(CrossMarketStrategy, redis_url=settings.redis_url)
    supervisor.register(RegimeGatedTCNStrategy, regime_redis_url=settings.redis_url)

    for strategy_cls in STRATEGY_CLASSES:
        await registry.register(strategy_cls.strategy_id)

    supervisor.start_all()
    loop = asyncio.get_running_loop()
    supervisor.on_budget_exhausted(_ErrorBudgetNotifier(registry, loop))

    classifier = RegimeClassifier()
    stop_event = asyncio.Event()

    async def _dispatch_handler(entry_id: str, data: dict) -> None:
        await _dispatch_and_publish(bus, supervisor, entry_id, data)

    async def _regime_handler(entry_id: str, data: dict) -> None:
        await _feed_regime_classifier(classifier, entry_id, data)

    logger.info("signal-service starting", extra={"strategies": [s.strategy_id for s in STRATEGY_CLASSES]})
    try:
        await asyncio.gather(
            bus.consume(MARKET_EVENT_STREAM, DISPATCH_GROUP, "signal-service-1", _dispatch_handler, stop_event=stop_event),
            bus.consume(MARKET_EVENT_STREAM, REGIME_GROUP, "regime-classifier-1", _regime_handler, stop_event=stop_event),
            _regime_publish_loop(redis_client, classifier, settings.regime_publish_interval_s, stop_event),
        )
    finally:
        supervisor.stop_all()


def main() -> None:
    settings = SignalServiceSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
