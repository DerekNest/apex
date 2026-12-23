"""CrossMarketStrategy — links a StatArb pair's equity dislocation to a
matching Polymarket contract, ported from three real (non-LLM) pieces of
arbiter that survive independently of the Gemini agentic loop wrapped
around them:

1. `presignal.py`'s sector→macro-keyword matching and composite strength
   scoring — genuinely deterministic ("no TF-IDF — just fast string
   matching so this runs synchronously"). Its `_mock_current_zscore` was a
   literal `random.Random`-seeded stub with a comment saying so
   ("in production: replace with live yfinance / polygon.io spread
   computation") — replaced here with the real z-score via
   common/spread_model.py, the same math StatArbStrategy uses.
2. `orchestrator.py`'s `compute_implied_equity_probability` — a real
   logistic-function bridge from an equity z-score to a probability
   comparable against a Polymarket `yes_price`. Its `2.2` constant matches
   StatArb's real `entry_z` default, which is itself evidence this formula
   was actually calibrated against real config, not invented for this port.
3. `orchestrator.py`'s `validate_directional_consistency` — flags/suppresses
   when the equity and Polymarket implied probabilities disagree or when
   both show near-zero conviction.

What's NOT ported: `polymarket.py`'s docstring says the search query text
("pair tickers + spread action + news context") was constructed BY Gemini
before being handed to the TF-IDF search — a third LLM touchpoint beyond
the two already found in Arbiter (see apex-verify-repo-claims-before-porting
memory). There's no deterministic equivalent to port for query
*construction* specifically, so this strategy builds the query from
`SECTOR_MACRO_QUERIES` (also a real, non-LLM dict already in arbiter's
polymarket.py, used there to seed the index rather than to query it) —
natural-language macro questions per sector, phrased similarly to how
Polymarket contracts themselves are phrased, which is what makes them a
reasonable deterministic substitute for a query TF-IDF can actually match
against.

**Exit logic — new, not ported.** Unlike StatArbStrategy, arbiter's
original orchestrator.py/presignal.py have no exit/close concept at all
(confirmed by reading the source, not assumed) — it was a one-shot
"detect dislocation, emit trade idea" advisory tool, never a full
position-lifecycle system. `_maybe_close` below is a deliberate policy
choice added here, not a port: close on whichever comes first of (1) the
equity z-score reaching `ZSCORE_PRESIGNAL_CEIL` — this strategy's whole
premise is firing *before* equity confirms, so once it does the
leading-indicator edge is spent and StatArbStrategy would independently
trade this pair once z reaches its own, higher entry threshold; (2) the
matched Polymarket contract's `yes_price` falling back below
`POLY_PROB_MIN` (or the contract aging out of the tracked window
entirely) — the informational signal that justified entry evaporated;
(3) a time-stop at `pair.half_life_days / 2`, the same value already used
as the signal's own `horizon`. Mirrors StatArbStrategy's four-way close
structure (breakdown/stop/time-stop/normal-exit) with cross-market-
appropriate analogues, but is a real design decision someone could
reasonably make differently — flagged as such, not presented as settled.
"""

from __future__ import annotations

import csv
import logging
import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from common.contracts import MarketEvent, MarketEventType
from common.daily_bars import DailyBarAggregator
from common.position_state import OpenPositionState, make_sync_position_reader
from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from common.spread_model import compute_spread
from common.tfidf import TfidfIndex

from ..strategy import Strategy

logger = logging.getLogger(__name__)

DEFAULT_PAIRS_CSV = Path(__file__).parent / "data" / "live_ranked_pairs.csv"

ZSCORE_WINDOW = 40
HEDGE_METHOD = "ols"
ENTRY_Z = 2.2  # same constant compute_implied_equity_probability's logistic curve is centered on

# presignal.py's real thresholds, ported as-is
POLY_PROB_MIN = 0.55
ZSCORE_PRESIGNAL_CEIL = 1.8
MATCH_SIMILARITY_THRESHOLD = 0.30  # semantic.py's real default (arbiter's polymarket.py used 0.35, but
# its own docstring says "lowered to 0.30 — financial queries against geopolitical contract text rarely
# exceed 0.35 due to vocabulary mismatch" — that's the more recent, corrected value)

# arbiter/backend/tools/polymarket.py's SECTOR_MACRO_QUERIES — real, non-LLM
# natural-language questions used to seed/query the TF-IDF index.
SECTOR_MACRO_QUERIES = {
    "financials": "Will the Fed cut rates in 2026?",
    "realestate": "Will the Fed cut rates in 2026?",
    "utilities": "Will the Fed cut rates in 2026?",
    "energy": "oil price 2026 OPEC production cut",
    "staples": "US recession 2026 consumer spending decline",
}
DEFAULT_MACRO_QUERY = "US recession 2026 tariffs trade war"

MAX_TRACKED_CONTRACTS = 500


@dataclass
class _PairConfig:
    pair_name: str
    sector: str
    ticker_y: str
    ticker_x: str
    score: float
    half_life_days: float


@dataclass
class _PairState:
    open: bool = False
    market_id: str | None = None  # which Polymarket contract justified the open position
    opened_day: date | None = None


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
                    score=float(row["score"]),
                    half_life_days=float(row["half_life"]),
                )
            )
    return pairs


def compute_implied_equity_probability(z_score: float, delta: float) -> float:
    """Ported verbatim from orchestrator.py's `dispatch_tool` branch for
    `compute_implied_equity_probability`. `abs(z)` so both long and short
    spreads get meaningful probabilities; `delta` carries the sign of the
    intended direction as a scaling term, matching the original call site.
    """
    return 1.0 / (1.0 + math.exp(-1.5 * delta * (abs(z_score) - ENTRY_Z)))


def validate_directional_consistency(p_poly: float, p_implied: float) -> tuple[float, str | None]:
    """Ported from orchestrator.py's `validate_directional_consistency`,
    translated from its categorical HIGH/MED/LOW + free-text rationale
    shape into a numeric confidence multiplier + short reason string
    (Signal.confidence is a float, not a category).

    Returns (confidence_multiplier, flag). flag is None when the two
    markets agree; otherwise a short string describing the disagreement,
    carried in supporting_metrics for audit rather than dropped.
    """
    if p_poly > 0.5 and p_implied < 0.5:
        return 0.5, "equity_bullish_polymarket_bearish"
    if p_poly < 0.5 and p_implied > 0.5:
        return 0.5, "polymarket_bullish_equity_bearish"
    return 1.0, None


class CrossMarketStrategy(Strategy):
    strategy_id = "cross_market"
    strategy_version = "1.0.0"

    def __init__(
        self,
        pairs_csv_path: Path = DEFAULT_PAIRS_CSV,
        redis_url: str | None = None,
        position_reader: Callable[[str], OpenPositionState | None] | None = None,
    ):
        # Built here, in the worker process, for the same reason as in
        # StatArbStrategy. `position_reader` is the injection point for tests.
        self._position_reader = position_reader
        if self._position_reader is None and redis_url:
            self._position_reader = make_sync_position_reader(redis_url, self.strategy_id)
        self._pending: deque[Signal] = deque()

        self._pairs = _load_pairs(pairs_csv_path)
        self._pairs_by_symbol: dict[str, list[_PairConfig]] = {}
        for p in self._pairs:
            self._pairs_by_symbol.setdefault(p.ticker_y, []).append(p)
            self._pairs_by_symbol.setdefault(p.ticker_x, []).append(p)

        self._bars = DailyBarAggregator()
        self._pair_last_evaluated_day: dict[str, date] = {}
        self._pair_state: dict[str, _PairState] = {p.pair_name: _PairState() for p in self._pairs}

        # market_id -> (question, yes_price) — rebuilt into a TfidfIndex
        # lazily, only when queried, since it only needs to reflect
        # whatever's currently known, not be rebuilt on every single tick.
        self._contracts: dict[str, tuple[str, float]] = {}
        self._index_stale = True
        self._index: TfidfIndex | None = None
        self._index_market_ids: list[str] = []

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        if event.event_type == MarketEventType.PREDICTION_MARKET_SNAPSHOT:
            self._ingest_contract(event)
            return None
        if event.event_type == MarketEventType.EQUITY_QUOTE:
            self._handle_equity_quote(event)
            # Pairs that share a ticker can signal on the same quote; the
            # rest go out on the next ones (same as StatArbStrategy).
            return self._pending.popleft() if self._pending else None
        return None

    def _ingest_contract(self, event: MarketEvent) -> None:
        question = event.payload.get("question")
        yes_price = event.payload.get("yes_price")
        if not question or yes_price is None:
            return
        self._contracts[event.symbol] = (question, yes_price)
        if len(self._contracts) > MAX_TRACKED_CONTRACTS:
            # drop an arbitrary oldest-inserted entry — dict preserves
            # insertion order, so this is the actual oldest
            oldest = next(iter(self._contracts))
            del self._contracts[oldest]
        self._index_stale = True

    def _handle_equity_quote(self, event: MarketEvent) -> None:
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
            and self._bars.day_count(pair.ticker_y) >= ZSCORE_WINDOW
            and self._bars.day_count(pair.ticker_x) >= ZSCORE_WINDOW
        )

    def _current_zscore(self, pair: _PairConfig) -> float | None:
        price_y = self._bars.series(pair.ticker_y)
        price_x = self._bars.series(pair.ticker_x)
        price_y, price_x = price_y.align(price_x, join="inner")
        if len(price_y) < ZSCORE_WINDOW:
            return None
        spread_df = compute_spread(price_y, price_x, window=ZSCORE_WINDOW, hedge_method=HEDGE_METHOD)
        spread_df = spread_df.dropna(subset=["zscore_smoothed"])
        if spread_df.empty:
            return None
        return float(spread_df["zscore_smoothed"].iloc[-1])

    def _rebuild_index_if_stale(self) -> None:
        if not self._index_stale:
            return
        self._index_market_ids = list(self._contracts.keys())
        questions = [self._contracts[mid][0] for mid in self._index_market_ids]
        self._index = TfidfIndex(questions) if questions else None
        self._index_stale = False

    def _best_matching_contract(self, sector: str) -> tuple[str, str, float, float] | None:
        """Returns (market_id, question, yes_price, similarity) for the
        best match above threshold, or None. Mirrors presignal.py's
        POLY_PROB_MIN pre-filter (only high-conviction contracts are worth
        matching against) combined with TF-IDF similarity instead of
        keyword-hit counting, since the TF-IDF engine (already built for
        news-ingest) is strictly more principled than a fixed keyword list.
        """
        self._rebuild_index_if_stale()
        if self._index is None:
            return None

        query = SECTOR_MACRO_QUERIES.get(sector, DEFAULT_MACRO_QUERY)
        scores = self._index.score(query)

        best_idx, best_score = None, 0.0
        for i, score in enumerate(scores):
            market_id = self._index_market_ids[i]
            _question, yes_price = self._contracts[market_id]
            if yes_price < POLY_PROB_MIN:
                continue
            if score > best_score:
                best_idx, best_score = i, score

        if best_idx is None or best_score < MATCH_SIMILARITY_THRESHOLD:
            return None

        market_id = self._index_market_ids[best_idx]
        question, yes_price = self._contracts[market_id]
        return market_id, question, yes_price, best_score

    def _evaluate_pair(self, pair: _PairConfig, completed_day: date) -> Signal | None:
        z = self._current_zscore(pair)
        if z is None:
            return None

        state = self._pair_state[pair.pair_name]
        self._reconcile_with_execution(pair, state)
        if state.open:
            return self._maybe_close(pair, state, z, completed_day)

        # presignal.py: pair must not have already triggered on the equity
        # side — the point of this strategy is catching the dislocation
        # *before* the equity spread confirms it, using Polymarket as a
        # leading indicator.
        if abs(z) >= ZSCORE_PRESIGNAL_CEIL:
            return None

        match = self._best_matching_contract(pair.sector)
        if match is None:
            return None
        market_id, question, yes_price, similarity = match

        delta = 1.0 if z < 0 else -1.0  # matches StatArb's open_long/open_short sign convention
        p_implied = compute_implied_equity_probability(z, delta)
        confidence_mult, disagreement_flag = validate_directional_consistency(yes_price, p_implied)

        # presignal.py's composite strength, ported as the base confidence
        # before the directional-consistency multiplier
        z_headroom = (ZSCORE_PRESIGNAL_CEIL - abs(z)) / ZSCORE_PRESIGNAL_CEIL
        base_strength = 0.4 * yes_price + 0.4 * pair.score + 0.2 * z_headroom
        confidence = max(0.0, min(1.0, base_strength * confidence_mult))

        if yes_price < 0.15 and p_implied < 0.15:  # both near-zero conviction — suppress, per orchestrator.py
            return None

        direction = Direction.LONG if delta > 0 else Direction.SHORT
        instrument_y = Instrument(symbol=pair.ticker_y, asset_class="equity", venue="alpaca")
        instrument_x = Instrument(symbol=pair.ticker_x, asset_class="equity", venue="alpaca")
        legs = [
            SignalLeg(instrument=instrument_y, direction=direction),
            SignalLeg(
                instrument=instrument_x,
                direction=Direction.SHORT if direction == Direction.LONG else Direction.LONG,
            ),
        ]

        generated_at = datetime.combine(completed_day, datetime.min.time(), tzinfo=timezone.utc)
        discriminator = f"{pair.pair_name}:{market_id}:{completed_day.isoformat()}"
        supporting_metrics = {
            "polymarket_probability": yes_price,
            "implied_equity_probability": p_implied,
            "similarity": similarity,
            "half_life_days": pair.half_life_days,
        }
        state.open = True
        state.market_id = market_id
        state.opened_day = completed_day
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
                type=StatisticalBasisType.MODEL_PROBABILITY,
                value=p_implied,
                supporting_metrics=supporting_metrics,
            ),
            horizon=timedelta(days=max(1, pair.half_life_days / 2)),  # presignal.py's
            # _estimate_time_to_dislocation: leading signal, so the expected
            # window is half the pair's normal mean-reversion half-life
            regime_context=disagreement_flag,
        )

    def _reconcile_with_execution(self, pair: _PairConfig, state: _PairState) -> None:
        """Make `state` agree with what Risk & Execution holds for this
        pair, as StatArbStrategy does (common/position_state.py). An entry
        is assumed to go through when it is emitted, and this corrects it
        if the risk gate rejected it. A failed lookup changes nothing."""
        if self._position_reader is None:
            return
        try:
            actual = self._position_reader(pair.pair_name)
        except Exception:
            logger.warning("open-position lookup failed for %s, keeping in-memory state", pair.pair_name, exc_info=True)
            return

        if actual is None:
            state.open = False
            state.market_id = None
            state.opened_day = None
        elif not state.open:
            # Held from before a restart. The contract that justified it is
            # not recorded, so `_maybe_close` skips that trigger and the
            # z-score and time stops still apply.
            state.open = True
            state.market_id = None
            state.opened_day = date.fromisoformat(actual["opened_on"])

    def _maybe_close(self, pair: _PairConfig, state: _PairState, z: float, completed_day: date) -> Signal | None:
        """See module docstring's "Exit logic" section for why each of
        these three triggers exists — a deliberate policy choice, not a
        port. Checked in order; the first one that fires wins, matching
        StatArbStrategy's `_decide`'s ordered-rule-checking structure."""
        reason: str | None = None
        if abs(z) >= ZSCORE_PRESIGNAL_CEIL:
            reason = "thesis_confirmed_by_equity"
        elif state.market_id is not None and (
            state.market_id not in self._contracts or self._contracts[state.market_id][1] < POLY_PROB_MIN
        ):
            reason = "polymarket_thesis_invalidated"
        elif state.opened_day is not None and (completed_day - state.opened_day).days >= max(1, pair.half_life_days / 2):
            reason = "time_stop"

        if reason is None:
            return None

        state.open = False
        state.market_id = None
        state.opened_day = None
        return self._build_close_signal(pair, completed_day, reason)

    def _build_close_signal(self, pair: _PairConfig, completed_day: date, reason: str) -> Signal:
        generated_at = datetime.combine(completed_day, datetime.min.time(), tzinfo=timezone.utc)
        instrument_y = Instrument(symbol=pair.ticker_y, asset_class="equity", venue="alpaca")
        instrument_x = Instrument(symbol=pair.ticker_x, asset_class="equity", venue="alpaca")
        legs = [
            SignalLeg(instrument=instrument_y, direction=Direction.FLAT),
            SignalLeg(instrument=instrument_x, direction=Direction.FLAT),
        ]
        discriminator = f"{pair.pair_name}:close:{completed_day.isoformat()}"
        return Signal(
            signal_id=deterministic_signal_id(self.strategy_id, discriminator),
            idempotency_key=discriminator,
            source_event_id=None,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            generated_at=generated_at,
            legs=legs,
            # Not a calibrated probability, same caveat as the entry
            # signal's confidence field — a close carries no directional
            # thesis to score, so this is a neutral placeholder.
            confidence=0.5,
            statistical_basis=StatisticalBasis(type=StatisticalBasisType.MODEL_PROBABILITY, value=0.5, supporting_metrics={}),
            horizon=timedelta(days=1),
            regime_context=reason,
        )
