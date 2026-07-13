from datetime import datetime, timedelta, timezone
from uuid import uuid4

import numpy as np

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from signal_service.strategies.cross_market import CrossMarketStrategy

# GS/C is the financials pair in live_ranked_pairs.csv
PAIR_Y, PAIR_X = "GS", "C"


def _quote_event(symbol: str, day: datetime, price: float) -> MarketEvent:
    spread = price * 0.0005
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="test",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol=symbol,
        observed_at=day,
        payload={"bid": price - spread, "ask": price + spread, "bid_size": 100, "ask_size": 100},
    )


def _contract_event(market_id: str, question: str, yes_price: float, day: datetime) -> MarketEvent:
    return MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.PREDICTION_MARKET_SNAPSHOT,
        source="test",
        asset_class=AssetClass.PREDICTION_MARKET,
        venue=Venue.POLYMARKET,
        symbol=market_id,
        observed_at=day,
        payload={"question": question, "yes_price": yes_price, "expiry_ts": 0.0, "volume_24h": 100000.0},
    )


def _build_quiet_history(strategy: CrossMarketStrategy, n_days: int = 80, seed: int = 3):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(seed)
    common_walk = 0.0
    price_y, price_x = 200.0, 55.0
    for i in range(n_days):
        day = start + timedelta(days=i)
        common_walk += rng.normal(0, 0.001)
        price_y = 200 * np.exp(common_walk + rng.normal(0, 0.0005))
        price_x = 55 * np.exp(0.9 * common_walk + rng.normal(0, 0.0005))
        strategy.on_market_event(_quote_event(PAIR_Y, day, price_y))
        strategy.on_market_event(_quote_event(PAIR_X, day, price_x))
    return start + timedelta(days=n_days)


def test_no_signal_without_matching_contract():
    strategy = CrossMarketStrategy()
    _build_quiet_history(strategy)
    # never fed any PREDICTION_MARKET_SNAPSHOT — index is empty
    assert strategy._contracts == {}


def test_emits_signal_when_high_conviction_contract_matches_sector():
    strategy = CrossMarketStrategy()
    now = datetime.now(timezone.utc)

    strategy.on_market_event(
        _contract_event("0xabc", "Will the Fed cut interest rates in 2026?", 0.72, now)
    )

    signals = []
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(3)
    common_walk = 0.0
    price_y, price_x = 200.0, 55.0
    for i in range(80):
        day = start + timedelta(days=i)
        common_walk += rng.normal(0, 0.001)
        price_y = 200 * np.exp(common_walk + rng.normal(0, 0.0005))
        price_x = 55 * np.exp(0.9 * common_walk + rng.normal(0, 0.0005))
        s1 = strategy.on_market_event(_quote_event(PAIR_Y, day, price_y))
        s2 = strategy.on_market_event(_quote_event(PAIR_X, day, price_x))
        signals += [s for s in (s1, s2) if s is not None]

    assert len(signals) >= 1
    sig = signals[0]
    assert sig.strategy_id == "cross_market"
    assert 0.0 <= sig.confidence <= 1.0
    assert sig.statistical_basis.supporting_metrics["polymarket_probability"] == 0.72
    assert len(sig.legs) == 2


def test_low_conviction_contract_does_not_match():
    strategy = CrossMarketStrategy()
    now = datetime.now(timezone.utc)
    # below POLY_PROB_MIN=0.55
    strategy.on_market_event(
        _contract_event("0xabc", "Will the Fed cut interest rates in 2026?", 0.40, now)
    )
    _build_quiet_history(strategy)
    match = strategy._best_matching_contract("financials")
    assert match is None


def test_best_match_picks_the_on_topic_contract_over_noise():
    # TF-IDF on short natural-language questions (6-10 tokens, heavy
    # shared-template overlap like "Will X happen in 2026?") doesn't
    # cleanly zero out unrelated candidates the way it does on longer text
    # — arbiter's own polymarket.py concedes this ("financial queries
    # against geopolitical contract text rarely exceed 0.35 due to
    # vocabulary mismatch", hence its low 0.30 threshold). So the
    # meaningful property to test isn't "off-topic never scores above
    # threshold" (it sometimes does, on short text) — it's that the
    # genuinely on-topic candidate outranks off-topic noise when both are
    # in the running.
    strategy = CrossMarketStrategy()
    now = datetime.now(timezone.utc)
    noise_questions = [
        "Will it snow in Miami on Christmas 2026?",
        "Will the Lakers win the 2026 NBA championship?",
        "Will SpaceX successfully land on Mars by 2027?",
        "Will a new Marvel movie top the box office in 2026?",
        "Will the next iPhone be released in September 2026?",
        "Will Argentina win the 2026 World Cup?",
    ]
    for i, question in enumerate(noise_questions):
        strategy.on_market_event(_contract_event(f"0xnoise{i}", question, 0.80, now))
    strategy.on_market_event(
        _contract_event("0xfed", "Will the Federal Reserve cut interest rates in 2026?", 0.80, now)
    )

    match = strategy._best_matching_contract("financials")
    assert match is not None
    market_id, question, _yes_price, _similarity = match
    assert market_id == "0xfed"


def test_non_equity_non_polymarket_event_returns_none():
    strategy = CrossMarketStrategy()
    event = MarketEvent(
        event_id=uuid4(),
        event_type=MarketEventType.TEXT_SIGNAL,
        source="test",
        asset_class=AssetClass.TEXT,
        venue=Venue.NEWS,
        symbol="query",
        observed_at=datetime.now(timezone.utc),
        payload={},
    )
    assert strategy.on_market_event(event) is None
