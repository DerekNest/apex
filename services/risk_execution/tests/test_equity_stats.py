import fakeredis
import pytest

from risk_execution.equity_stats import EquityStatsTracker


@pytest.fixture
def redis_client():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def test_current_stats_none_below_min_trades(redis_client):
    tracker = EquityStatsTracker(redis_client, min_trades=5)
    for pnl in [10.0, -5.0]:
        await tracker.record_trade("GS/C", pnl)

    assert await tracker.current_stats("GS/C") is None


async def test_current_stats_computes_win_rate_and_avg_win_loss(redis_client):
    tracker = EquityStatsTracker(redis_client, min_trades=3)
    for pnl in [100.0, -50.0, 200.0, -25.0, 150.0]:  # 3 wins, 2 losses
        await tracker.record_trade("GS/C", pnl)

    stats = await tracker.current_stats("GS/C")
    assert stats is not None
    assert stats.win_rate == pytest.approx(3 / 5)
    assert stats.avg_win == pytest.approx((100.0 + 200.0 + 150.0) / 3)
    assert stats.avg_loss == pytest.approx((-50.0 - 25.0) / 2)


async def test_one_sided_history_is_reported_not_hidden(redis_client):
    """All-wins and all-losses used to both come back as None, which made
    a pair that only ever lost indistinguishable from one with no history
    (and so eligible for bootstrap sizing forever)."""
    tracker = EquityStatsTracker(redis_client, min_trades=3)
    for pnl in [10.0, 20.0, 30.0]:
        await tracker.record_trade("GS/C", pnl)
    for pnl in [-10.0, -20.0, -30.0]:
        await tracker.record_trade("PSX/VLO", pnl)

    winners = await tracker.current_stats("GS/C")
    assert (winners.win_rate, winners.avg_win, winners.avg_loss) == (1.0, pytest.approx(20.0), 0.0)
    losers = await tracker.current_stats("PSX/VLO")
    assert (losers.win_rate, losers.avg_win, losers.avg_loss) == (0.0, 0.0, pytest.approx(-20.0))


async def test_window_actually_evicts_old_trades(redis_client):
    tracker = EquityStatsTracker(redis_client, window_size=2, min_trades=2)
    await tracker.record_trade("GS/C", -500.0)  # will be evicted
    await tracker.record_trade("GS/C", 10.0)
    await tracker.record_trade("GS/C", -5.0)  # window is now [-5.0, 10.0]

    stats = await tracker.current_stats("GS/C")
    assert stats is not None
    assert stats.avg_loss == pytest.approx(-5.0)  # NOT -500 -> proves eviction happened


async def test_pairs_are_tracked_independently(redis_client):
    tracker = EquityStatsTracker(redis_client, min_trades=1)
    await tracker.record_trade("GS/C", 100.0)
    await tracker.record_trade("PSX/VLO", -50.0)

    assert (await tracker.current_stats("PSX/VLO")).avg_win == 0.0  # GS/C's win is not PSX/VLO's
    await tracker.record_trade("PSX/VLO", 50.0)
    stats = await tracker.current_stats("PSX/VLO")
    assert stats.avg_win == pytest.approx(50.0)
    assert stats.avg_loss == pytest.approx(-50.0)
