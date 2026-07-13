from datetime import datetime, timedelta, timezone
from uuid import uuid4

import numpy as np

from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue
from common.signal_contracts import Direction
from signal_service.strategies.statarb import StatArbStrategy

PAIR_Y, PAIR_X = "PSX", "VLO"  # first pair in live_ranked_pairs.csv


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


def _feed_day(strategy: StatArbStrategy, day: datetime, price_y: float, price_x: float):
    sig_y = strategy.on_market_event(_quote_event(PAIR_Y, day, price_y))
    sig_x = strategy.on_market_event(_quote_event(PAIR_X, day, price_x))
    return sig_y, sig_x


def test_no_signal_before_enough_history():
    strategy = StatArbStrategy(zscore_window=40)
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(1)
    signals = []
    for i in range(10):
        day = start + timedelta(days=i)
        walk = rng.normal(0, 0.001)
        sig_y, sig_x = _feed_day(strategy, day, 100 * np.exp(walk * i), 60 * np.exp(walk * i))
        signals += [s for s in (sig_y, sig_x) if s is not None]
    assert signals == []


def test_dislocation_triggers_entry_signal_with_correct_direction():
    strategy = StatArbStrategy(zscore_window=40)
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(42)

    common_walk = 0.0
    price_y, price_x = 100.0, 60.0

    # 80 quiet days: compute_spread's rolling z-score needs window (40) +
    # min_periods (window//2=20) - 1 = 59 rows of non-NaN spread before it
    # produces its first non-NaN value at all, so a short history never
    # fires — this needs comfortably more than just `window` days.
    n_quiet = 80
    for i in range(n_quiet):
        day = start + timedelta(days=i)
        common_walk += rng.normal(0, 0.002)
        price_y = 100 * np.exp(common_walk + rng.normal(0, 0.001))
        price_x = 60 * np.exp(0.6 * common_walk + rng.normal(0, 0.001))
        _feed_day(strategy, day, price_y, price_x)

    # Noise during the quiet period can itself randomly cross entry_z, so
    # only signals from here on are attributable to the deliberate shock.
    dislocation_signals = []

    # dislocation: Y drifts up hard relative to X — spread blows out positive
    for i in range(n_quiet, n_quiet + 10):
        day = start + timedelta(days=i)
        price_y *= 1.03
        sig_y, sig_x = _feed_day(strategy, day, price_y, price_x)
        dislocation_signals += [s for s in (sig_y, sig_x) if s is not None]

    entries = [s for s in dislocation_signals if any(leg.direction != Direction.FLAT for leg in s.legs)]
    assert len(entries) >= 1

    entry = entries[0]
    assert entry.strategy_id == "statarb"
    assert entry.statistical_basis.value != 0
    # Y spiked up relative to X -> spread too high -> short Y, long X
    y_leg = next(leg for leg in entry.legs if leg.instrument.symbol == PAIR_Y)
    x_leg = next(leg for leg in entry.legs if leg.instrument.symbol == PAIR_X)
    assert y_leg.direction == Direction.SHORT
    assert x_leg.direction == Direction.LONG
    assert x_leg.weight is not None


def test_unknown_symbol_returns_none():
    strategy = StatArbStrategy(zscore_window=40)
    event = _quote_event("NOTAPAIR", datetime(2024, 1, 1, tzinfo=timezone.utc), 50.0)
    assert strategy.on_market_event(event) is None


def test_non_equity_event_returns_none():
    strategy = StatArbStrategy(zscore_window=40)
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
