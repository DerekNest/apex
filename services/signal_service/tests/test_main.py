import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import fakeredis

from common.bus import EventBus
from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue, deterministic_event_id
from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from signal_service.main import SIGNALS_STREAM, _dispatch_and_publish, _feed_regime_classifier
from signal_service.regime_classifier import RegimeClassifier
from signal_service.runtime import StrategySupervisor
from signal_service.strategy import Strategy


class _AlwaysSignalStrategy(Strategy):
    strategy_id = "test.always_signal"
    strategy_version = "1.0.0"

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        return Signal(
            signal_id=deterministic_signal_id(self.strategy_id, str(event.event_id)),
            idempotency_key=str(event.event_id),
            source_event_id=event.event_id,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            generated_at=event.observed_at,
            legs=[SignalLeg(instrument=Instrument(symbol=event.symbol, asset_class="equity", venue="alpaca"), direction=Direction.LONG)],
            confidence=0.9,
            statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=2.5),
            horizon=timedelta(days=1),
        )


class _NeverSignalStrategy(Strategy):
    strategy_id = "test.never_signal"
    strategy_version = "1.0.0"

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        return None


def _equity_event() -> MarketEvent:
    now = datetime.now(timezone.utc)
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="test",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol="AAPL",
        observed_at=now,
        payload={"bid": 100.0, "ask": 100.1, "bid_size": 1, "ask_size": 1},
    )


async def test_dispatch_and_publish_forwards_signal_to_signals_stream():
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    bus = EventBus(redis_client)

    supervisor = StrategySupervisor(timeout_s=5.0)
    supervisor.register(_AlwaysSignalStrategy)
    supervisor.start_all()
    try:
        event = _equity_event()
        await _dispatch_and_publish(bus, supervisor, "0-1", event.model_dump(mode="json"))

        entries = await redis_client.xrange(SIGNALS_STREAM, min="-", max="+")
        assert len(entries) == 1
        import json

        published = json.loads(entries[0][1]["data"])
        assert published["strategy_id"] == "test.always_signal"
    finally:
        supervisor.stop_all()


async def test_dispatch_and_publish_publishes_nothing_when_no_signals():
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    bus = EventBus(redis_client)

    supervisor = StrategySupervisor(timeout_s=5.0)
    supervisor.register(_NeverSignalStrategy)
    supervisor.start_all()
    try:
        event = _equity_event()
        await _dispatch_and_publish(bus, supervisor, "0-1", event.model_dump(mode="json"))
        entries = await redis_client.xrange(SIGNALS_STREAM, min="-", max="+")
        assert entries == []
    finally:
        supervisor.stop_all()


async def test_feed_regime_classifier_ingests_prediction_market_events_only():
    classifier = RegimeClassifier()

    now = time.time()

    def _pm_event(i: int) -> MarketEvent:
        return MarketEvent(
            event_id=uuid4(),
            event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
            source="test",
            asset_class=AssetClass.PREDICTION_MARKET,
            venue=Venue.POLYMARKET,
            symbol="MKT1",
            observed_at=datetime.now(timezone.utc),
            payload={
                "question": "test",
                "yes_price": 0.5 + i * 0.001,
                "expiry_ts": now + 86400,
                "volume_24h": 1000.0,
                "best_bid": 0.49 + i * 0.001,
                "best_ask": 0.51 + i * 0.001,
                "bid_depth": 100.0,
                "ask_depth": 100.0,
            },
        )

    # RegimeClassifier.ingest -> FeatureBuffer.is_ready() needs >= 11 ticks
    # before a market shows up in tracked_market_count at all — a single
    # tick (this test's first draft) never crosses that threshold.
    for i in range(12):
        await _feed_regime_classifier(classifier, f"0-{i}", _pm_event(i).model_dump(mode="json"))
    assert classifier.tracked_market_count == 1

    equity_event = _equity_event()
    await _feed_regime_classifier(classifier, "0-99", equity_event.model_dump(mode="json"))
    assert classifier.tracked_market_count == 1  # unchanged — equity events are ignored


async def test_seed_closes_come_from_stored_bars(monkeypatch):
    import pandas as pd

    from signal_service.main import STATARB_SEED_BARS, _load_seed_closes

    index = pd.date_range("2024-01-01", periods=STATARB_SEED_BARS + 50, freq="D")
    frame = pd.DataFrame({"GS": range(len(index)), "C": range(len(index))}, index=index)

    async def load_prices(session_factory, symbols):
        assert {"GS", "C"} <= set(symbols)
        return frame

    monkeypatch.setattr("validation.bars_loader.load_prices", load_prices)
    seed = await _load_seed_closes(None)
    assert len(seed["GS"]) == STATARB_SEED_BARS
    assert seed["GS"][-1] == (index[-1].date(), float(len(index) - 1))


async def test_unreachable_database_starts_the_strategy_unseeded(monkeypatch):
    from signal_service.main import _load_seed_closes

    async def load_prices(session_factory, symbols):
        raise ConnectionError("no database")

    monkeypatch.setattr("validation.bars_loader.load_prices", load_prices)
    assert await _load_seed_closes(None) == {}
