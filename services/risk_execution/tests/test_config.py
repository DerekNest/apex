from risk_execution.config import ALPACA_LIVE_BASE_URL, ALPACA_PAPER_BASE_URL, RiskExecutionSettings, resolve_alpaca_base_url


def test_defaults_are_paper_and_both_live_flags_false():
    settings = RiskExecutionSettings()
    assert settings.enable_live_equities_execution is False
    assert settings.enable_live_polymarket_execution is False
    assert resolve_alpaca_base_url(settings) == ALPACA_PAPER_BASE_URL


def test_live_equities_flag_resolves_to_live_url():
    settings = RiskExecutionSettings(enable_live_equities_execution=True)
    assert resolve_alpaca_base_url(settings) == ALPACA_LIVE_BASE_URL


def test_live_polymarket_flag_does_not_affect_alpaca_url():
    settings = RiskExecutionSettings(enable_live_polymarket_execution=True)
    assert resolve_alpaca_base_url(settings) == ALPACA_PAPER_BASE_URL
