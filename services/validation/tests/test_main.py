from common.validation_contracts import StrategyStatus
from validation.config import ValidationSettings
from validation.main import STRATEGY_IDS, _register_strategies
from validation.registry import StrategyRegistry


async def test_register_strategies_creates_all_as_candidate(session_factory):
    registry = StrategyRegistry(session_factory)
    settings = ValidationSettings()

    await _register_strategies(registry, settings)

    for strategy_id in STRATEGY_IDS:
        assert await registry.get_status(strategy_id) == StrategyStatus.CANDIDATE


async def test_register_strategies_is_idempotent_and_preserves_existing_status(session_factory):
    registry = StrategyRegistry(session_factory)
    settings = ValidationSettings()

    await _register_strategies(registry, settings)
    # promote one strategy out of CANDIDATE
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    await registry.record_validation_result("statarb", now - timedelta(days=1), now, "sharpe", 1.2, 0.5)
    assert await registry.get_status("statarb") == StrategyStatus.LIVE

    # re-running registration (e.g. a service restart) must not reset it
    await _register_strategies(registry, settings)
    assert await registry.get_status("statarb") == StrategyStatus.LIVE
