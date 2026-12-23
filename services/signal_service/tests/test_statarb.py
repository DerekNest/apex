from datetime import datetime, timedelta, timezone
from uuid import uuid4

import numpy as np
import pytest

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


def _pair_path(rng, n_days: int, drift_from: int | None = None, drift_per_day: float = 0.006):
    """(price_y, price_x) per day for a cointegrated pair; from day
    `drift_from` on, Y drifts away from X by `drift_per_day` a day."""
    common_walk = 0.0
    for i in range(n_days):
        common_walk += rng.normal(0, 0.01)
        drift = drift_per_day * max(0, i - drift_from + 1) if drift_from is not None else 0.0
        yield (
            100 * np.exp(common_walk + drift + rng.normal(0, 0.001)),
            60 * np.exp(0.6 * common_walk + rng.normal(0, 0.001)),
        )


def _is_entry(signal) -> bool:
    return any(leg.direction != Direction.FLAT for leg in signal.legs)


def _run(strategy, prices, start):
    signals = []
    for i, (price_y, price_x) in enumerate(prices):
        signals += [(i, s) for s in _feed_day(strategy, start + timedelta(days=i), price_y, price_x) if s is not None]
    return signals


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

    # 80 quiet days of a cointegrated pair, then Y drifts up relative to X
    # while both keep following the common factor. (The dislocation has to
    # keep the two legs' returns correlated: freezing X, as an earlier
    # version of this test did, is exactly what detect_regime calls a
    # "breakdown", and the strategy rightly refuses to enter one.)
    n_quiet = 80
    dislocation_signals = []
    for i, (price_y, price_x) in enumerate(_pair_path(rng, n_quiet + 10, drift_from=n_quiet)):
        sig_y, sig_x = _feed_day(strategy, start + timedelta(days=i), price_y, price_x)
        if i >= n_quiet:
            # Noise during the quiet period can itself randomly cross
            # entry_z, so only signals from here on count.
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


START = datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_hedge_ratio_is_fit_once_and_held_fixed():
    """Validation fits the hedge on the train window and holds it for the
    whole test window; the live strategy must trade on the same thing, not
    on a hedge re-estimated every day."""
    strategy = StatArbStrategy(zscore_window=40)
    signals = _run(strategy, _pair_path(np.random.default_rng(42), 90, drift_from=80), START)

    hedges = {s.statistical_basis.supporting_metrics["hedge_ratio"] for _, s in signals}
    assert len(signals) >= 2
    assert len(hedges) == 1
    assert hedges == {strategy._pair_state["PSX/VLO"].hedge_ratio}


def test_rejected_entry_does_not_leave_strategy_stuck_in_a_phantom_position():
    """Risk & Execution reports no open position (the entry was rejected):
    the strategy must go back to flat and offer the entry again, and must
    never emit a close for a position that was never opened."""
    strategy = StatArbStrategy(zscore_window=40, position_reader=lambda pair_name: None)
    signals = [s for i, s in _run(strategy, _pair_path(np.random.default_rng(42), 90, drift_from=80), START) if i >= 80]

    assert len(signals) >= 2
    assert all(_is_entry(s) for s in signals)


def test_without_feedback_strategy_assumes_its_entry_went_through():
    strategy = StatArbStrategy(zscore_window=40)
    signals = [s for i, s in _run(strategy, _pair_path(np.random.default_rng(42), 90, drift_from=80), START) if i >= 80]

    assert _is_entry(signals[0])
    assert not _is_entry(signals[1])  # stop-out close of the position it believes it holds


def test_open_position_is_adopted_after_restart():
    """A fresh strategy instance (restart / respawned worker) remembers
    nothing, but execution still holds a long spread opened 3 days before
    the end of the quiet period. The strategy must pick it up — and so
    close it — rather than open a second position on top."""
    opened_on = (START + timedelta(days=76)).date()
    reader = lambda pair_name: {"direction": 1, "opened_on": opened_on.isoformat()} if pair_name == "PSX/VLO" else None
    strategy = StatArbStrategy(zscore_window=40, position_reader=reader)
    signals = [s for i, s in _run(strategy, _pair_path(np.random.default_rng(42), 90, drift_from=80), START) if i >= 80]

    # Spread blows out against a long-spread position -> stop-loss close,
    # never a (short) entry while execution says a position is open.
    assert signals and not _is_entry(signals[0])


def test_failed_position_lookup_keeps_in_memory_state():
    def broken_reader(pair_name):
        raise ConnectionError("redis down")

    strategy = StatArbStrategy(zscore_window=40, position_reader=broken_reader)
    signals = [s for i, s in _run(strategy, _pair_path(np.random.default_rng(42), 90, drift_from=80), START) if i >= 80]

    assert _is_entry(signals[0]) and not _is_entry(signals[1])  # same as the no-feedback case


def test_seeded_history_allows_a_decision_on_the_first_live_days():
    """Unseeded, the strategy needs `zscore_window` live days before it
    can decide anything. Seeded from stored daily bars, the same price
    path produces its entry within days of going live."""
    prices = list(_pair_path(np.random.default_rng(42), 90, drift_from=80))
    seed_days = 80
    seed = {
        PAIR_Y: [((START + timedelta(days=i)).date(), p[0]) for i, p in enumerate(prices[:seed_days])],
        PAIR_X: [((START + timedelta(days=i)).date(), p[1]) for i, p in enumerate(prices[:seed_days])],
    }

    seeded = StatArbStrategy(zscore_window=40, seed_closes=seed)
    live_signals = []
    for i, (price_y, price_x) in enumerate(prices[seed_days:], start=seed_days):
        live_signals += [s for s in _feed_day(seeded, START + timedelta(days=i), price_y, price_x) if s is not None]
    assert live_signals and _is_entry(live_signals[0])

    unseeded = StatArbStrategy(zscore_window=40)
    assert _run(unseeded, prices[seed_days:], START + timedelta(days=seed_days)) == []


def test_adopted_position_keeps_the_hedge_ratio_it_was_opened_with():
    prices = list(_pair_path(np.random.default_rng(42), 90, drift_from=80))
    reader = lambda pair_name: {"direction": 1, "opened_on": "2024-03-17", "hedge_ratio": 0.77}
    strategy = StatArbStrategy(zscore_window=40, position_reader=reader)
    signals = _run(strategy, prices, START)
    assert signals
    assert {s.statistical_basis.supporting_metrics["hedge_ratio"] for _, s in signals} == {0.77}


def test_pairs_sharing_a_ticker_all_get_their_signal():
    """EQR/UDR, EQR/AVB and EQR/MAA dislocate on the same day and EQR is
    the last quote in, so all three complete on one event."""
    rng = np.random.default_rng(42)
    paths = list(_pair_path(rng, 90, drift_from=80))
    strategy = StatArbStrategy(zscore_window=40)
    first_entry_day: dict[str, int] = {}
    for i, (eqr, other) in enumerate(paths):
        day = START + timedelta(days=i)
        events = [_quote_event(t, day, other) for t in ("UDR", "AVB", "MAA")] + [_quote_event("EQR", day, eqr)]
        events += [_quote_event("EQR", day, eqr)] * 2  # later quotes the same day
        for s in map(strategy.on_market_event, events):
            if s is not None and i >= 80 and _is_entry(s):
                first_entry_day.setdefault(s.legs[1].instrument.symbol, i)
    assert set(first_entry_day) == {"UDR", "AVB", "MAA"}
    assert len(set(first_entry_day.values())) == 1


def test_live_signals_use_the_same_spread_as_validation():
    """Seeded with a train window and fed the test window day by day, the
    live strategy must see the hedge ratio and z-score the walk-forward
    harness computes for those days."""
    import pandas as pd

    from validation.statarb_fold_backtest import _seeded_test_spread

    n_train = 252
    prices = list(_pair_path(np.random.default_rng(7), n_train + 80, drift_from=n_train + 60))
    index = pd.DatetimeIndex([START.replace(tzinfo=None) + timedelta(days=i) for i in range(len(prices))])
    frame = pd.DataFrame(prices, columns=[PAIR_Y, PAIR_X], index=index)
    validated = _seeded_test_spread(frame.iloc[:n_train], frame.iloc[n_train:], PAIR_Y, PAIR_X, 40, "ols")

    seed = {sym: [(ts.date(), px) for ts, px in frame[sym].iloc[:n_train].items()] for sym in (PAIR_Y, PAIR_X)}
    live = StatArbStrategy(zscore_window=40, seed_closes=seed)
    signals = [s for _, s in _run(live, prices[n_train:], START + timedelta(days=n_train))]

    compared = [s for s in signals if s.generated_at >= START + timedelta(days=n_train + 60)]
    assert compared
    for s in compared:
        row = validated.loc[pd.Timestamp(s.generated_at.date())]
        # rel 1e-3: the quote mid round-trips the price, and the smoothing starts from a different bar
        assert s.statistical_basis.supporting_metrics["hedge_ratio"] == pytest.approx(row["hedge_ratio"], rel=1e-3)
        assert s.statistical_basis.value == pytest.approx(row["zscore_smoothed"], rel=1e-3)


def test_position_written_by_execution_is_readable_by_the_strategy(monkeypatch):
    """Both ends of common/position_state.py against one Redis: the async
    writer in Risk & Execution and the sync reader a worker builds itself."""
    import asyncio
    from datetime import date

    import fakeredis
    import redis

    from common import position_state

    server = fakeredis.FakeServer()
    monkeypatch.setattr(redis, "from_url", lambda url, **kw: fakeredis.FakeRedis(server=server, **kw))
    strategy = StatArbStrategy(redis_url="redis://unused")

    async def write(action, *args):
        client = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        await action(client, "statarb", "PSX/VLO", *args)

    asyncio.run(write(position_state.record_open, -1, date(2024, 3, 1), 0.8))
    assert strategy._position_reader("PSX/VLO") == {"direction": -1, "opened_on": "2024-03-01", "hedge_ratio": 0.8}
    asyncio.run(write(position_state.record_closed))
    assert strategy._position_reader("PSX/VLO") is None
