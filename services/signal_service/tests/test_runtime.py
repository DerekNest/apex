import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from signal_service.runtime import StrategySupervisor
from signal_service.strategy import Strategy


def _make_event() -> MarketEvent:
    now = datetime.now(timezone.utc)
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="test",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol="AAPL",
        observed_at=now,
        payload={},
    )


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
            legs=[
                SignalLeg(
                    instrument=Instrument(symbol=event.symbol, asset_class="equity", venue="alpaca"),
                    direction=Direction.LONG,
                )
            ],
            confidence=0.9,
            statistical_basis=StatisticalBasis(type=StatisticalBasisType.ZSCORE, value=2.5),
            horizon=timedelta(days=1),
        )


class _AlwaysRaisesStrategy(Strategy):
    strategy_id = "test.always_raises"
    strategy_version = "1.0.0"

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        raise RuntimeError("boom")


class _HangsForeverStrategy(Strategy):
    strategy_id = "test.hangs"
    strategy_version = "1.0.0"

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        time.sleep(60)
        return None


def test_dispatch_collects_signal_from_healthy_strategy():
    sup = StrategySupervisor(timeout_s=2.0)
    sup.register(_AlwaysSignalStrategy)
    sup.start_all()
    try:
        signals = sup.dispatch(_make_event())
        assert len(signals) == 1
        assert signals[0].strategy_id == "test.always_signal"
    finally:
        sup.stop_all()


def test_dispatch_isolates_exception_and_tracks_error_budget():
    sup = StrategySupervisor(timeout_s=2.0, error_budget_threshold=2)
    sup.register(_AlwaysRaisesStrategy)
    sup.start_all()
    exhausted = []
    sup.on_budget_exhausted(lambda sid: exhausted.append(sid))
    try:
        signals1 = sup.dispatch(_make_event())
        assert signals1 == []
        signals2 = sup.dispatch(_make_event())
        assert signals2 == []
        assert exhausted == ["test.always_raises"]

        # exceptions don't kill the worker process, only hangs do
        handle = sup._workers["test.always_raises"]
        assert handle.process.is_alive()
    finally:
        sup.stop_all()


def test_dispatch_kills_and_respawns_hung_worker():
    sup = StrategySupervisor(timeout_s=0.5)
    sup.register(_HangsForeverStrategy)
    sup.start_all()
    try:
        handle = sup._workers["test.hangs"]
        original_pid = handle.process.pid

        signals = sup.dispatch(_make_event())

        assert signals == []
        assert handle.process.pid != original_pid
        assert handle.process.is_alive()
    finally:
        sup.stop_all()
