from datetime import datetime, timedelta, timezone

from common.validation_contracts import StrategyStatus
from validation.registry import StrategyRegistry

WS = datetime(2026, 1, 1, tzinfo=timezone.utc)
WE = WS + timedelta(days=7)


async def _record(registry, strategy_id, metric_type, value, threshold):
    return await registry.record_validation_result(strategy_id, WS, WE, metric_type, value, threshold)


async def test_register_is_idempotent(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    await registry.register("statarb")  # second call must not reset anything
    assert await registry.get_status("statarb") == StrategyStatus.CANDIDATE


async def test_candidate_promotes_to_live_on_first_pass(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    result = await _record(registry, "statarb", "sharpe", 1.2, 0.5)
    assert result.resulting_status == StrategyStatus.LIVE
    assert await registry.get_status("statarb") == StrategyStatus.LIVE


async def test_candidate_stays_candidate_on_fail(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    result = await _record(registry, "statarb", "sharpe", 0.1, 0.5)
    assert result.resulting_status == StrategyStatus.CANDIDATE
    assert await registry.get_status("statarb") == StrategyStatus.CANDIDATE


async def test_live_demotes_to_shadow_after_n_consecutive_failures(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=3)
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE
    assert await registry.get_status("statarb") == StrategyStatus.LIVE

    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail 1
    assert await registry.get_status("statarb") == StrategyStatus.LIVE
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail 2
    assert await registry.get_status("statarb") == StrategyStatus.LIVE
    result = await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail 3 -> demote
    assert result.resulting_status == StrategyStatus.SHADOW
    assert await registry.get_status("statarb") == StrategyStatus.SHADOW


async def test_live_failure_streak_resets_on_a_pass(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=3)
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE

    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail 1
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail 2
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass -> resets streak
    assert await registry.get_status("statarb") == StrategyStatus.LIVE

    # two more failures should NOT demote yet since the streak reset
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)
    result = await _record(registry, "statarb", "sharpe", 0.1, 0.5)
    assert result.resulting_status == StrategyStatus.LIVE


async def test_shadow_promotes_to_validating_after_m_consecutive_passes(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=1, promotion_threshold=3)
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # 1 fail -> SHADOW (threshold=1)
    assert await registry.get_status("statarb") == StrategyStatus.SHADOW

    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 1
    assert await registry.get_status("statarb") == StrategyStatus.SHADOW
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 2
    assert await registry.get_status("statarb") == StrategyStatus.SHADOW
    result = await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 3 -> VALIDATING
    assert result.resulting_status == StrategyStatus.VALIDATING


async def test_shadow_pass_streak_resets_on_a_single_failure(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=1, promotion_threshold=3)
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # -> SHADOW

    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 1
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail -> resets streak
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 1 (again)
    result = await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # pass 2, not yet 3
    assert result.resulting_status == StrategyStatus.SHADOW


async def test_validating_promotes_to_live_on_pass_or_back_to_shadow_on_fail(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb", demotion_threshold=1, promotion_threshold=1)
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE
    await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # -> SHADOW
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # 1 pass, threshold=1 -> VALIDATING
    assert await registry.get_status("statarb") == StrategyStatus.VALIDATING

    result = await _record(registry, "statarb", "sharpe", 0.1, 0.5)  # fail while validating -> SHADOW
    assert result.resulting_status == StrategyStatus.SHADOW


async def test_brier_metric_uses_lower_is_better(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("cross_market")
    # brier 0.15 <= threshold 0.20 -> passes despite being a "low" number
    result = await _record(registry, "cross_market", "brier", 0.15, 0.20)
    assert result.passed is True
    assert result.resulting_status == StrategyStatus.LIVE


async def test_error_budget_exhausted_forces_benched_and_blocks_further_auto_transitions(session_factory):
    registry = StrategyRegistry(session_factory)
    await registry.register("statarb")
    await _record(registry, "statarb", "sharpe", 1.0, 0.5)  # -> LIVE
    await registry.record_error_budget_exhausted("statarb", reason="hung 3 times")
    assert await registry.get_status("statarb") == StrategyStatus.BENCHED

    # a validation result arriving afterwards must not un-bench it automatically
    result = await _record(registry, "statarb", "sharpe", 1.0, 0.5)
    assert result.resulting_status == StrategyStatus.BENCHED
    assert await registry.get_status("statarb") == StrategyStatus.BENCHED


async def test_unregistered_strategy_raises(session_factory):
    registry = StrategyRegistry(session_factory)
    try:
        await _record(registry, "nonexistent", "sharpe", 1.0, 0.5)
        assert False, "expected ValueError"
    except ValueError:
        pass
