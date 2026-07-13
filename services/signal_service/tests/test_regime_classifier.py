import fakeredis
import numpy as np
import pytest

from common.tcn_pipeline import OrderBookSnapshot
from signal_service.regime_classifier import RegimeClassifier, publish_current_regime


def _snapshot(prob: float, spread: float, now: float, i: int) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        timestamp=now + i * 60,
        best_bid=prob - spread / 2,
        best_ask=prob + spread / 2,
        bid_depth=200,
        ask_depth=200,
        volume_1h=500,
        trade_count=5,
        last_trade_price=prob,
        last_trade_size=10,
        expiry_ts=now + 10 * 86400,
    )


def _feed_market(classifier, market_id, probs, spread, now):
    for i, p in enumerate(probs):
        classifier.ingest(market_id, _snapshot(p, spread, now, i))


def test_no_label_before_enough_markets_and_history():
    classifier = RegimeClassifier()
    rng = np.random.default_rng(1)
    probs = 0.5 + np.cumsum(rng.normal(0, 0.001, 20))
    _feed_market(classifier, "M1", probs, 0.01, now=0.0)
    assert classifier.current_label() is None


def test_distinguishes_quiet_from_volatile_regime():
    classifier = RegimeClassifier()
    rng = np.random.default_rng(2)

    # Quiet period: 3 markets, tight spreads, low prob movement, ticked
    # together (interleaved) so all three are "ready" and contributing to
    # every aggregate point from early on.
    n_quiet = 60
    quiet_probs = {
        m: 0.5 + np.cumsum(rng.normal(0, 0.0008, n_quiet)) for m in ("A", "B", "C")
    }
    for i in range(n_quiet):
        for m in ("A", "B", "C"):
            classifier.ingest(m, _snapshot(float(quiet_probs[m][i]), 0.01, now=0.0, i=i))

    quiet_label = classifier.current_label()
    assert quiet_label is not None

    # Volatile period: same three markets, wide spreads, large swings
    n_volatile = 60
    vol_probs = {
        m: np.clip(0.5 + np.cumsum(rng.normal(0, 0.03, n_volatile)), 0.02, 0.98) for m in ("A", "B", "C")
    }
    for i in range(n_volatile):
        for m in ("A", "B", "C"):
            classifier.ingest(m, _snapshot(float(vol_probs[m][i]), 0.08, now=1e6, i=i))

    volatile_label = classifier.current_label()
    assert volatile_label is not None
    assert volatile_label != quiet_label
    assert volatile_label == "volatile"


async def test_publish_current_regime_writes_to_redis():
    classifier = RegimeClassifier()
    rng = np.random.default_rng(3)
    n = 50
    probs = {m: 0.5 + np.cumsum(rng.normal(0, 0.001, n)) for m in ("A", "B", "C")}
    for i in range(n):
        for m in ("A", "B", "C"):
            classifier.ingest(m, _snapshot(float(probs[m][i]), 0.01, now=0.0, i=i))

    assert classifier.current_label() is not None

    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    await publish_current_regime(redis_client, classifier)
    stored = await redis_client.get("regime:prediction_market")
    assert stored == classifier.current_label()
