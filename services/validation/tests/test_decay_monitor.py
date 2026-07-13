from datetime import datetime, timezone

import fakeredis
import numpy as np
import pytest

from common.validation_contracts import StrategyStatus
from validation.decay_monitor import DecayMonitor, check_and_record_decay
from validation.registry import StrategyRegistry


@pytest.fixture
def redis_client():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def test_no_score_before_any_observations(redis_client):
    monitor = DecayMonitor(redis_client, window_size=10)
    assert await monitor.current_sharpe("statarb") is None
    assert await monitor.current_brier("cross_market") is None


async def test_returns_window_caps_at_window_size(redis_client):
    monitor = DecayMonitor(redis_client, window_size=5)
    for i in range(10):
        await monitor.record_return("statarb", 0.001 * i)
    assert await monitor.observation_count("statarb", "sharpe") == 5


async def test_current_sharpe_reflects_consistently_positive_returns(redis_client):
    # Small noise around a positive mean, not a literal constant: a
    # zero-variance series is a degenerate case annualized_sharpe treats
    # as "no evidence of edge" (returns 0.0) rather than infinite Sharpe.
    monitor = DecayMonitor(redis_client, window_size=30)
    rng = np.random.default_rng(0)
    for r in rng.normal(0.002, 0.0005, 20):
        await monitor.record_return("statarb", float(r))
    sharpe = await monitor.current_sharpe("statarb")
    assert sharpe is not None and sharpe > 0


async def test_current_brier_reflects_prediction_quality(redis_client):
    monitor = DecayMonitor(redis_client, window_size=30)
    for _ in range(10):
        await monitor.record_probability_outcome("cross_market", 0.9, 1.0)
        await monitor.record_probability_outcome("cross_market", 0.1, 0.0)
    brier = await monitor.current_brier("cross_market")
    assert brier is not None and brier < 0.05  # near-perfect calibration


async def test_check_and_record_decay_waits_for_min_observations(redis_client, session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")

    monitor = DecayMonitor(redis_client, window_size=30)
    for _ in range(5):
        await monitor.record_return("statarb", 0.001)

    result = await check_and_record_decay(monitor, registry, "statarb", "sharpe", threshold=0.5, min_observations=10)
    assert result is None
    assert await registry.get_status("statarb") == StrategyStatus.CANDIDATE


async def test_check_and_record_decay_feeds_registry_state_machine(redis_client, session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=1)

    await registry.record_validation_result(
        "statarb", datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 8, tzinfo=timezone.utc), "sharpe", 1.0, 0.5
    )  # -> LIVE

    monitor = DecayMonitor(redis_client, window_size=30)
    for _ in range(15):
        await monitor.record_return("statarb", -0.01)  # consistently bad

    result = await check_and_record_decay(monitor, registry, "statarb", "sharpe", threshold=0.5, min_observations=10)
    assert result is not None
    assert result.passed is False
    assert result.resulting_status == StrategyStatus.SHADOW
    assert await registry.get_status("statarb") == StrategyStatus.SHADOW
