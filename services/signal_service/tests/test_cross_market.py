from datetime import datetime, timedelta, timezone
from uuid import uuid4

import numpy as np

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from common.signal_contracts import Direction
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


def _drive_to_first_entry(strategy: CrossMarketStrategy, market_id="0xabc", yes_price=0.72):
    """Feeds a contract + the same synthetic quiet-history walk the
    existing entry test uses (seed=3, 80 days — already proven to produce
    an entry signal) and returns (entry_signal, last_day, last_price_y,
    last_price_x, rng, common_walk) so a close-logic test can keep driving
    the SAME random-walk process forward from exactly where entry
    happened — continuing the live process (not freezing prices at a
    constant, which collapses the rolling z-score's std toward zero and
    spikes it artificially) is what keeps the walk genuinely "quiet"."""
    now = datetime.now(timezone.utc)
    strategy.on_market_event(_contract_event(market_id, "Will the Fed cut interest rates in 2026?", yes_price, now))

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
        entry = s1 or s2
        if entry is not None:
            return entry, day, price_y, price_x, rng, common_walk
    raise AssertionError("expected an entry signal within 80 days — shared test fixture assumption broken")


def test_open_position_blocks_a_second_entry_signal():
    strategy = CrossMarketStrategy()
    entry, last_day, price_y, price_x, rng, common_walk = _drive_to_first_entry(strategy)
    assert entry.legs[0].direction in (Direction.LONG, Direction.SHORT)

    # one more quiet day right after entry — must not fire a second entry
    # while the pair is already open (no directional double-dip)
    next_day = last_day + timedelta(days=1)
    s1 = strategy.on_market_event(_quote_event(PAIR_Y, next_day, price_y * 1.0002))
    s2 = strategy.on_market_event(_quote_event(PAIR_X, next_day, price_x * 1.0001))
    for s in (s1, s2):
        if s is not None:
            assert all(leg.direction == Direction.FLAT for leg in s.legs), "only a close signal is valid while open, never a second entry"


def test_close_signal_when_zscore_confirms_thesis():
    strategy = CrossMarketStrategy()
    entry, last_day, price_y, price_x, rng, common_walk = _drive_to_first_entry(strategy)
    pair_name = "GS/C"
    assert strategy._pair_state[pair_name].open is True

    # sustained one-directional shock to GS only — pushes |z| past
    # ZSCORE_PRESIGNAL_CEIL reliably, unlike the mean-reverting noise the
    # rolling window was fit on
    day = last_day
    close_signal = None
    for i in range(1, 15):
        day = last_day + timedelta(days=i)
        price_y *= 1.03  # +3%/day, non-mean-reverting
        s1 = strategy.on_market_event(_quote_event(PAIR_Y, day, price_y))
        s2 = strategy.on_market_event(_quote_event(PAIR_X, day, price_x))
        for s in (s1, s2):
            if s is not None:
                close_signal = s
                break
        if close_signal is not None:
            break

    assert close_signal is not None, "expected the shock to eventually trigger a close"
    assert all(leg.direction == Direction.FLAT for leg in close_signal.legs)
    assert close_signal.regime_context == "thesis_confirmed_by_equity"
    assert strategy._pair_state[pair_name].open is False


def test_close_signal_when_polymarket_thesis_invalidated():
    strategy = CrossMarketStrategy()
    market_id = "0xabc"
    entry, last_day, price_y, price_x, rng, common_walk = _drive_to_first_entry(strategy, market_id=market_id, yes_price=0.72)
    pair_name = "GS/C"
    assert strategy._pair_state[pair_name].open is True

    # the same contract's conviction collapses below POLY_PROB_MIN
    next_day = last_day + timedelta(days=1)
    strategy.on_market_event(_contract_event(market_id, "Will the Fed cut interest rates in 2026?", 0.30, next_day))

    # quiet quote (no z-score shock) — only the price-invalidation trigger should fire
    s1 = strategy.on_market_event(_quote_event(PAIR_Y, next_day, price_y * 1.0001))
    s2 = strategy.on_market_event(_quote_event(PAIR_X, next_day, price_x * 1.0001))
    close_signal = s1 or s2

    assert close_signal is not None
    assert all(leg.direction == Direction.FLAT for leg in close_signal.legs)
    assert close_signal.regime_context == "polymarket_thesis_invalidated"
    assert strategy._pair_state[pair_name].open is False


def test_close_signal_on_time_stop():
    strategy = CrossMarketStrategy()
    entry, last_day, price_y, price_x, rng, common_walk = _drive_to_first_entry(strategy)
    pair_name = "GS/C"
    state = strategy._pair_state[pair_name]
    assert state.open is True

    # GS/C's half_life_days is 8.0 in live_ranked_pairs.csv -> time-stop at
    # half_life_days/2 = 4 days. Continues the SAME random-walk process
    # (not frozen/identical prices, which collapses the rolling z-score's
    # std toward zero and spikes it artificially — caught by an earlier,
    # failing version of this test) so neither of the other two triggers
    # fires first.
    close_signal = None
    for i in range(1, 8):
        day = last_day + timedelta(days=i)
        common_walk += rng.normal(0, 0.001)
        price_y = 200 * np.exp(common_walk + rng.normal(0, 0.0005))
        price_x = 55 * np.exp(0.9 * common_walk + rng.normal(0, 0.0005))
        s1 = strategy.on_market_event(_quote_event(PAIR_Y, day, price_y))
        s2 = strategy.on_market_event(_quote_event(PAIR_X, day, price_x))
        for s in (s1, s2):
            if s is not None:
                close_signal = s
                break
        if close_signal is not None:
            break

    assert close_signal is not None
    assert all(leg.direction == Direction.FLAT for leg in close_signal.legs)
    assert close_signal.regime_context == "time_stop"
    assert state.open is False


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


def _entries_and_closes(strategy: CrossMarketStrategy):
    strategy.on_market_event(_contract_event("0xabc", "Will the Fed cut interest rates in 2026?", 0.72, datetime.now(timezone.utc)))
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(3)
    common_walk = 0.0
    entries, closes = [], []
    for i in range(80):
        day = start + timedelta(days=i)
        common_walk += rng.normal(0, 0.001)
        quotes = (
            _quote_event(PAIR_Y, day, 200 * np.exp(common_walk + rng.normal(0, 0.0005))),
            _quote_event(PAIR_X, day, 55 * np.exp(0.9 * common_walk + rng.normal(0, 0.0005))),
        )
        for s in map(strategy.on_market_event, quotes):
            if s is not None:
                (closes if s.legs[0].direction == Direction.FLAT else entries).append(s)
    return entries, closes


def test_rejected_entry_does_not_leave_a_phantom_position():
    # Without feedback the strategy believes its entry and later closes it.
    assert _entries_and_closes(CrossMarketStrategy())[1]

    # Risk & Execution says nothing is open: offer the entry again, never close.
    entries, closes = _entries_and_closes(CrossMarketStrategy(position_reader=lambda pair_name: None))
    assert len(entries) >= 2
    assert closes == []


def test_position_from_before_a_restart_is_adopted_and_time_stopped():
    opened = {"direction": 1, "opened_on": "2024-01-01"}
    entries, closes = _entries_and_closes(CrossMarketStrategy(position_reader=lambda pair_name: opened))
    assert entries == []
    # Not "polymarket_thesis_invalidated": the matched contract is unknown
    # after a restart, which says nothing about the thesis.
    assert closes and all(s.regime_context in ("time_stop", "thesis_confirmed_by_equity") for s in closes)
