"""Confirms `RegimeGatedTCNStrategy(regime_redis_url=...)` survives being
constructed inside an actual multiprocessing worker process — the real
risk this module exists to avoid is a pickling failure or a dead
connection object crossing the process boundary, which a same-process
unit test wouldn't catch."""

from datetime import datetime, timezone
from uuid import uuid4

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from signal_service.runtime import StrategySupervisor
from signal_service.strategies.regime_gated_tcn import RegimeGatedTCNStrategy


def _snapshot_event() -> MarketEvent:
    now = datetime.now(timezone.utc)
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
        source="test",
        asset_class=AssetClass.PREDICTION_MARKET,
        venue=Venue.POLYMARKET,
        symbol="MKT1",
        observed_at=now,
        payload={
            "question": "test",
            "yes_price": 0.5,
            "expiry_ts": now.timestamp() + 86400,
            "volume_24h": 1000.0,
            "best_bid": 0.49,
            "best_ask": 0.51,
            "bid_depth": 100.0,
            "ask_depth": 100.0,
        },
    )


def test_strategy_with_regime_redis_url_survives_worker_process_construction():
    # redis://localhost:6379/0 doesn't need to be reachable for this test —
    # redis-py's from_url() is lazy and only connects on first command, and
    # the pipeline isn't ready yet after a single tick, so on_market_event
    # returns before ever calling the regime reader. This test's whole
    # point is proving construction-time pickling/unpickling works, not
    # exercising the regime lookup itself.
    supervisor = StrategySupervisor(timeout_s=5.0)
    supervisor.register(RegimeGatedTCNStrategy, regime_redis_url="redis://localhost:6379/0")
    supervisor.start_all()
    try:
        signals = supervisor.dispatch(_snapshot_event())
        assert signals == []
        handle = supervisor._workers["regime_gated_tcn"]
        assert handle.process.is_alive()
        assert handle.error_budget.consecutive_failures == 0
    finally:
        supervisor.stop_all()
