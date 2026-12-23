"""StatArbStrategy — pairs mean-reversion, ported from
StatisticalArbitrageEngine/signal_generator.py's entry/exit/stop state
machine on top of common/spread_model.py.

**Evaluation cadence — the one deliberate deviation from a literal port,
and why:** StatisticalArbitrageEngine's walk-forward
backtest (walk_forward.py) ran entirely on DAILY bars, and live_trader.py
is confirmed to run as a once-daily EOD batch job (Task Scheduler, market-
on-close orders) — not an intraday strategy. This service's `on_market_event`
interface is fired on every incoming equities-ingest quote tick (every few
seconds), which is a different cadence than what was ever validated. Rather
than silently run the validated entry/exit thresholds against intraday
noise they were never tuned for, this strategy internally gates itself:
it consumes every tick to track the current day's last-seen price, but
only evaluates the entry/exit/stop logic once, when a NEW day's first tick
arrives — using the just-completed day's last price as that day's close.
This keeps the ported math honest to what was actually validated instead
of quietly changing the strategy's real-world behavior by porting it into
a faster loop.

**The hedge ratio is held fixed, as in validation.** The walk-forward
harness fits the hedge ratio on the train window and applies it unchanged
for the whole test year (validation/statarb_fold_backtest.py). An earlier
version of this strategy re-estimated it every day with a rolling
regression, so the z-scores it traded on were not the ones that were
validated. It now fits the hedge once from the history available before
the decision day (`common.spread_model.fixed_hedge_spread`, the same
function validation calls) and refits only after `HEDGE_REFIT_BARS`
trading days, and only while flat — the live analogue of moving to the
next fold.

**History is seeded, state is reconciled.** `seed_closes` pre-loads stored
daily bars (signal_service/main.py reads them from `daily_bars`) so the
first decision does not wait `zscore_window` live days and a restart does
not start from nothing. `redis_url` enables the open-position feedback in
common/position_state.py: before each decision the strategy checks what
Risk & Execution actually holds for the pair and corrects its own state,
so a rejected entry no longer leaves it believing in a position. Both are
optional; without them the strategy behaves as a self-contained state
machine (tests, or a run with no Redis/Postgres).

**Position sizing is intentionally not here.** The original's `vol_mult`
regime-based size modifier was dead code in the source (`int(1 * 0.5) or 1`
truncates to 0, which is falsy, so `or 1` always wins — it never actually
changed position size). That's moot anyway: real sizing (Kelly fraction,
vol-scaling, drawdown circuit breakers) is Risk's job in Phase 4, per
ARCHITECTURE.md §1.4 — this strategy only ever emits directional legs,
never a size.
"""

from __future__ import annotations

import csv
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from common.contracts import MarketEvent, MarketEventType
from common.daily_bars import DailyBarAggregator
from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from common.position_state import OpenPositionState, make_sync_position_reader
from common.spread_model import compute_spread, detect_regime, fixed_hedge_spread

from ..strategy import Strategy

logger = logging.getLogger(__name__)

DEFAULT_PAIRS_CSV = Path(__file__).parent / "data" / "live_ranked_pairs.csv"

# StatisticalArbitrageEngine/config.py SignalConfig — "mode-invariant: 2.0σ
# entry is a statistical requirement, not a parameter to tune" — ported as
# the real, validated defaults, not re-derived.
DEFAULT_ENTRY_Z = 2.2
DEFAULT_EXIT_Z = 0.5
DEFAULT_STOP_Z = 3.2
DEFAULT_ZSCORE_WINDOW = 40
DEFAULT_HEDGE_METHOD = "ols"
TIME_STOP_BARS = 45
BUFFER_MAXLEN = 300  # comfortably more than detect_regime's 126-day lookback
HEDGE_REFIT_BARS = 252  # one walk-forward test window (validation/walk_forward.py's test_years=1)


@dataclass
class _PairConfig:
    pair_name: str
    sector: str
    ticker_y: str
    ticker_x: str
    half_life_days: float


@dataclass
class _PairState:
    position: int = 0  # -1, 0, +1 spread position
    hold_count: int = 0
    hedge_ratio: float | None = None  # fixed once fit; see module docstring
    bars_since_hedge_fit: int = 0


def universe_tickers(csv_path: Path | None = None) -> list[str]:
    tickers: set[str] = set()
    for p in _load_pairs(csv_path or DEFAULT_PAIRS_CSV):
        tickers.update((p.ticker_y, p.ticker_x))
    return sorted(tickers)


def _load_pairs(csv_path: Path) -> list[_PairConfig]:
    pairs = []
    with open(csv_path, newline="") as f:
        for row in csv.DictReader(f):
            pairs.append(
                _PairConfig(
                    pair_name=row["pair"],
                    sector=row["sector"],
                    ticker_y=row["ticker_y"],
                    ticker_x=row["ticker_x"],
                    half_life_days=float(row["half_life"]),
                )
            )
    return pairs


class StatArbStrategy(Strategy):
    strategy_id = "statarb"
    strategy_version = "1.0.0"

    def __init__(
        self,
        pairs_csv_path: Path = DEFAULT_PAIRS_CSV,
        entry_z: float = DEFAULT_ENTRY_Z,
        exit_z: float = DEFAULT_EXIT_Z,
        stop_z: float = DEFAULT_STOP_Z,
        zscore_window: int = DEFAULT_ZSCORE_WINDOW,
        hedge_method: str = DEFAULT_HEDGE_METHOD,
        seed_closes: dict[str, list[tuple[date, float]]] | None = None,
        redis_url: str | None = None,
        position_reader: Callable[[str], OpenPositionState | None] | None = None,
    ):
        self.entry_z = entry_z
        self.exit_z = exit_z
        self.stop_z = stop_z
        self.zscore_window = zscore_window
        self.hedge_method = hedge_method

        self._pairs = _load_pairs(pairs_csv_path)
        self._pairs_by_symbol: dict[str, list[_PairConfig]] = {}
        for p in self._pairs:
            self._pairs_by_symbol.setdefault(p.ticker_y, []).append(p)
            self._pairs_by_symbol.setdefault(p.ticker_x, []).append(p)

        self._bars = DailyBarAggregator(buffer_maxlen=BUFFER_MAXLEN)
        self._pair_state: dict[str, _PairState] = {p.pair_name: _PairState() for p in self._pairs}
        self._pair_last_evaluated_day: dict[str, date] = {}
        self._pending: deque[Signal] = deque()

        for symbol, closes in (seed_closes or {}).items():
            if symbol in self._pairs_by_symbol:
                self._bars.seed(symbol, closes)

        # Built here, not passed in: this runs inside the worker process
        # after unpickling, and a live Redis connection can't cross that
        # boundary (same reasoning as regime_reader.py). `position_reader`
        # is the in-process injection point for tests.
        self._position_reader = position_reader
        if self._position_reader is None and redis_url:
            self._position_reader = make_sync_position_reader(redis_url, self.strategy_id)

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        # One quote can complete the day for several pairs that share a
        # ticker (EQR is in three), but this interface returns one signal
        # per event. The rest wait for the next quotes, seconds later. An
        # earlier version returned the first signal and never evaluated
        # the remaining pairs that day.
        self._ingest_quote(event)
        return self._pending.popleft() if self._pending else None

    def _ingest_quote(self, event: MarketEvent) -> None:
        if event.event_type != MarketEventType.EQUITY_QUOTE:
            return
        symbol = event.symbol
        if symbol not in self._pairs_by_symbol:
            return

        bid = event.payload.get("bid")
        ask = event.payload.get("ask")
        if not bid or not ask:
            return
        mid = (bid + ask) / 2.0
        day = event.observed_at.date()

        completed_day = self._bars.roll(symbol, day, mid)
        if completed_day is None:
            return

        for pair in self._pairs_by_symbol[symbol]:
            if self._pair_last_evaluated_day.get(pair.pair_name) == completed_day:
                continue
            if not self._both_legs_ready(pair, completed_day):
                continue
            self._pair_last_evaluated_day[pair.pair_name] = completed_day
            signal = self._evaluate_pair(pair, completed_day)
            if signal is not None:
                self._pending.append(signal)

    def _both_legs_ready(self, pair: _PairConfig, completed_day: date) -> bool:
        return (
            self._bars.has_day(pair.ticker_y, completed_day)
            and self._bars.has_day(pair.ticker_x, completed_day)
            and self._bars.day_count(pair.ticker_y) >= self.zscore_window
            and self._bars.day_count(pair.ticker_x) >= self.zscore_window
        )

    def _evaluate_pair(self, pair: _PairConfig, completed_day: date) -> Signal | None:
        price_y = self._bars.series(pair.ticker_y)
        price_x = self._bars.series(pair.ticker_x)
        price_y, price_x = price_y.align(price_x, join="inner")
        if len(price_y) < self.zscore_window:
            return None

        state = self._pair_state[pair.pair_name]
        self._reconcile_with_execution(pair, state, price_y.index)

        if state.hedge_ratio is None or (state.position == 0 and state.bars_since_hedge_fit >= HEDGE_REFIT_BARS):
            # Fit on history BEFORE the day being decided, exactly as the
            # walk-forward fits on train and decides on test.
            fitted = self._fit_hedge(price_y.iloc[:-1], price_x.iloc[:-1])
            if fitted is None and state.hedge_ratio is None:
                return None
            if fitted is not None:
                state.hedge_ratio = fitted
                state.bars_since_hedge_fit = 0
        state.bars_since_hedge_fit += 1
        hedge_ratio = state.hedge_ratio

        spread_df = fixed_hedge_spread(np.log(price_y), np.log(price_x), hedge_ratio, self.zscore_window)
        spread_df = spread_df.dropna(subset=["zscore_smoothed"])
        if spread_df.empty:
            return None

        regimes = detect_regime(spread_df)
        regime = regimes.iloc[-1]

        z_prev = spread_df["zscore_smoothed"].iloc[-1]

        # min_hold: ported from signal_generator.py's actual computation
        # (rolling std of the z-score's own 60-bar volatility) — note this
        # is what the source really runs, even though config.py separately
        # declares an unused `min_hold_bars=1` default that generate_signals
        # never reads. Porting the real behavior, not the unused config.
        raw_min_hold = spread_df["zscore"].rolling(60).std().mean()
        min_hold = 3 if pd.isna(raw_min_hold) or raw_min_hold == 0 else max(3, int(raw_min_hold * 2))

        action = self._decide(state, regime, z_prev, min_hold)
        if action is None:
            return None

        return self._build_signal(pair, completed_day, z_prev, hedge_ratio, regime, action)

    def _fit_hedge(self, price_y: pd.Series, price_x: pd.Series) -> float | None:
        if len(price_y) < self.zscore_window:
            return None
        hedges = compute_spread(price_y, price_x, window=self.zscore_window, hedge_method=self.hedge_method)["hedge_ratio"].dropna()
        return float(hedges.iloc[-1]) if not hedges.empty else None

    def _reconcile_with_execution(self, pair: _PairConfig, state: _PairState, bar_days: pd.Index) -> None:
        """Make `state` agree with what Risk & Execution actually holds
        for this pair (common/position_state.py). No reader configured, or
        Redis unreachable: keep the in-memory state — a failed lookup is
        not evidence that the position is gone."""
        if self._position_reader is None:
            return
        try:
            actual = self._position_reader(pair.pair_name)
        except Exception:
            logger.warning("open-position lookup failed for %s — keeping in-memory state", pair.pair_name, exc_info=True)
            return

        if actual is None:
            if state.position != 0:
                # The entry was rejected or never filled, or the position
                # was closed outside this strategy. Either way: flat.
                logger.info("%s: strategy state was %+d but no open position exists — resetting to flat", pair.pair_name, state.position)
                state.position = 0
                state.hold_count = 0
            return

        if state.position != actual["direction"]:
            # A position this process doesn't remember (restart, respawned
            # worker) or a close that has not gone through. Adopt it, with
            # the hold count rebuilt from the bars since it was opened.
            opened_on = date.fromisoformat(actual["opened_on"])
            state.position = actual["direction"]
            state.hold_count = max(1, sum(1 for d in bar_days if d >= opened_on))
            if actual.get("hedge_ratio") is not None:
                # Keep judging the position on the spread it was opened on.
                # Refitting here would move the z-score under an open trade.
                state.hedge_ratio = actual["hedge_ratio"]
            logger.info("%s: adopted open position %+d from execution (held %d bars)", pair.pair_name, state.position, state.hold_count)

    def _decide(self, state: _PairState, regime: str, z_prev: float, min_hold: int) -> str | None:
        """Returns "open_long" | "open_short" | "close" | None. Mutates
        `state` in place — optimistically: an entry is assumed to go
        through, and `_reconcile_with_execution` corrects that on the next
        evaluation if it did not. Same rule ordering as signal_generator.py's
        generate_signals: breakdown-force-close, then stop-loss, then
        time-stop, then normal exit, then entry."""
        if regime == "breakdown":
            if state.position != 0:
                state.position = 0
                state.hold_count = 0
                return "close"
            return None

        if state.position == 0:
            if z_prev <= -self.entry_z:
                state.position = 1
                state.hold_count = 1
                return "open_long"
            elif z_prev >= self.entry_z:
                state.position = -1
                state.hold_count = 1
                return "open_short"
            return None

        state.hold_count += 1

        if abs(z_prev) >= self.stop_z:
            state.position = 0
            state.hold_count = 0
            return "close"

        if state.hold_count > TIME_STOP_BARS:
            state.position = 0
            state.hold_count = 0
            return "close"

        if state.hold_count >= min_hold and abs(z_prev) <= self.exit_z:
            state.position = 0
            state.hold_count = 0
            return "close"

        return None

    def _build_signal(
        self,
        pair: _PairConfig,
        completed_day: date,
        z_prev: float,
        hedge_ratio: float,
        regime: str,
        action: str,
    ) -> Signal:
        generated_at = datetime.combine(completed_day, datetime.min.time(), tzinfo=timezone.utc)
        instrument_y = Instrument(symbol=pair.ticker_y, asset_class="equity", venue="alpaca")
        instrument_x = Instrument(symbol=pair.ticker_x, asset_class="equity", venue="alpaca")

        if action == "close":
            legs = [
                SignalLeg(instrument=instrument_y, direction=Direction.FLAT),
                SignalLeg(instrument=instrument_x, direction=Direction.FLAT),
            ]
        elif action == "open_long":
            # long spread: long Y, short X
            legs = [
                SignalLeg(instrument=instrument_y, direction=Direction.LONG),
                SignalLeg(instrument=instrument_x, direction=Direction.SHORT, weight=hedge_ratio),
            ]
        else:  # open_short
            legs = [
                SignalLeg(instrument=instrument_y, direction=Direction.SHORT),
                SignalLeg(instrument=instrument_x, direction=Direction.LONG, weight=hedge_ratio),
            ]

        # Confidence heuristic: how far |z| sits between the exit and stop
        # thresholds, clipped to [0,1]. This is NOT a calibrated probability
        # — Signal.confidence is the strategy's own output, distinct from
        # ValidationResult (ARCHITECTURE.md §2.4), which is the only
        # ground-truth score.
        span = self.stop_z - self.exit_z
        confidence = 0.5 if span <= 0 else max(0.0, min(1.0, (abs(z_prev) - self.exit_z) / span))

        discriminator = f"{pair.pair_name}:{action}:{completed_day.isoformat()}"
        return Signal(
            signal_id=deterministic_signal_id(self.strategy_id, discriminator),
            idempotency_key=discriminator,
            source_event_id=None,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            generated_at=generated_at,
            legs=legs,
            confidence=confidence,
            statistical_basis=StatisticalBasis(
                type=StatisticalBasisType.ZSCORE,
                value=float(z_prev),
                supporting_metrics={
                    "hedge_ratio": hedge_ratio,
                    "half_life_days": pair.half_life_days,
                    "entry_z": self.entry_z,
                    "exit_z": self.exit_z,
                    "stop_z": self.stop_z,
                },
            ),
            horizon=timedelta(days=max(1, pair.half_life_days)),
            regime_context=regime,
        )
