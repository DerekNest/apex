import time
from datetime import datetime, timezone
from uuid import uuid4

import numpy as np

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from common.signal_contracts import Direction
from signal_service.strategies.regime_gated_tcn import RegimeGatedTCNStrategy

MARKET_ID = "MKT1"


def _snapshot_event(market_id, prob, spread, now, i):
    payload = {
        "question": "test market",
        "yes_price": float(prob),
        "expiry_ts": now + 15 * 86400,
        "volume_24h": 1000.0,
        "best_bid": float(prob - spread / 2),
        "best_ask": float(prob + spread / 2),
        "bid_depth": 200.0,
        "ask_depth": 200.0,
    }
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
        source="test",
        asset_class=AssetClass.PREDICTION_MARKET,
        venue=Venue.POLYMARKET,
        symbol=market_id,
        observed_at=datetime.fromtimestamp(now + i * 60, tz=timezone.utc),
        payload=payload,
    )


def _feed(strategy, n=90, seed=11, market_id=MARKET_ID):
    now = time.time()
    rng = np.random.default_rng(seed)
    prob = 0.5
    signals = []
    for i in range(n):
        prob += rng.normal(0, 0.01)
        prob = np.clip(prob, 0.02, 0.98)
        spread = rng.uniform(0.01, 0.03)
        sig = strategy.on_market_event(_snapshot_event(market_id, prob, spread, now, i))
        if sig is not None:
            signals.append(sig)
    return signals


def test_no_signal_before_pipeline_ready():
    strategy = RegimeGatedTCNStrategy()
    signals = _feed(strategy, n=40)  # well under the ~75 ticks needed
    assert signals == []


def test_real_checkpoint_produces_directionally_consistent_signal():
    strategy = RegimeGatedTCNStrategy()
    signals = _feed(strategy, n=90, seed=11)
    assert len(signals) >= 1

    sig = signals[-1]
    assert sig.strategy_id == "regime_gated_tcn"
    metrics = sig.statistical_basis.supporting_metrics
    edge = metrics["edge"]
    direction = sig.legs[0].direction
    if edge > 0:
        assert direction == Direction.LONG
    else:
        assert direction == Direction.SHORT
    assert abs(edge) > 0.04
    assert 0.0 <= sig.confidence <= 1.0


def test_blocked_when_regime_reports_volatile():
    strategy = RegimeGatedTCNStrategy(regime_reader=lambda: "volatile")
    signals = _feed(strategy, n=90, seed=11)
    assert signals == []


def test_allowed_when_regime_unknown():
    strategy = RegimeGatedTCNStrategy(regime_reader=lambda: None)
    signals = _feed(strategy, n=90, seed=11)
    assert len(signals) >= 1


def test_allowed_when_regime_quiet():
    strategy = RegimeGatedTCNStrategy(regime_reader=lambda: "quiet")
    signals = _feed(strategy, n=90, seed=11)
    assert len(signals) >= 1


def test_non_prediction_market_event_returns_none():
    strategy = RegimeGatedTCNStrategy()
    event = MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="test",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol="AAPL",
        observed_at=datetime.now(timezone.utc),
        payload={"bid": 100.0, "ask": 100.1, "bid_size": 1, "ask_size": 1},
    )
    assert strategy.on_market_event(event) is None
