"""Correlated-group exposure — ARCHITECTURE.md §2.3:

"`CORRELATED_GROUP` exists specifically for the scenario named in the
mandate: a StatArb pair and a CrossMarket signal both exposed to the same
underlying must be evaluated against a shared exposure cap, not two
independent per-strategy caps that silently sum to double the intended
risk. Grouping is config, not inferred — Phase 4 will need an explicit
correlated-group mapping (e.g. by underlying symbol / sector), which is a
Risk-layer concern, not something strategies declare about themselves."

**Grouping key: underlying ticker.** Not derived here — generalized
directly from a real, working control already found in
StatisticalArbitrageEngine/backtester.py's `_approved_pairs`: a
diversification filter that caps each ticker's pair-exposure count at 2
before approving a pair for capital allocation
(`if ticker_counts.get(ty, 0) < 2 and ticker_counts.get(tx, 0) < 2`). That
was scoped to StatArb's own pairs only; this module is the same rule
generalized across strategies (any signal touching ticker "GS", whether
from StatArbStrategy or CrossMarketStrategy, counts against GS's shared
cap) — which is exactly the cross-strategy scenario §2.3 names.

Also carries `PAIR_BLACKLIST` — StatisticalArbitrageEngine/config.py's
real, hand-curated list of pairs "permanently banned from trading
regardless of screening results" (its own comments name the specific
regime-shift reason for each one) — a genuine, not fabricated, hard block
independent of Kelly sizing or exposure counts.
"""

from __future__ import annotations

import csv
from pathlib import Path

from common.execution_contracts import BreachAction, RiskLimit, RiskLimitType, RiskScope

DEFAULT_PAIRS_CSV = Path(__file__).parent.parent / "signal_service" / "strategies" / "data" / "live_ranked_pairs.csv"

# StatisticalArbitrageEngine/config.py's RiskConfig.pair_blacklist, ported
# verbatim including the reason comments.
PAIR_BLACKLIST: frozenset[str] = frozenset(
    {
        "O/AVB",  # net lease vs residential REIT — COVID artifact
        "EQR/ESS",  # Sun Belt vs coastal diverged post-2021 migration
        "C/PNC",  # global SIFI vs regional — different rate sensitivity
    }
)

MAX_CORRELATED_EXPOSURE_PER_TICKER = 2  # backtester.py's real diversification cap


def is_blacklisted(pair_name: str) -> bool:
    return pair_name in PAIR_BLACKLIST


def build_correlated_group_limits(pairs_csv_path: Path = DEFAULT_PAIRS_CSV) -> list[RiskLimit]:
    """One RiskLimit per underlying ticker in the pair universe, threshold
    = MAX_CORRELATED_EXPOSURE_PER_TICKER, breach_action=BLOCK."""
    tickers: set[str] = set()
    with open(pairs_csv_path, newline="") as f:
        for row in csv.DictReader(f):
            tickers.add(row["ticker_y"])
            tickers.add(row["ticker_x"])

    return [
        RiskLimit(
            limit_id=f"correlated_group_{ticker}",
            scope=RiskScope.CORRELATED_GROUP,
            scope_key=ticker,
            limit_type=RiskLimitType.MAX_CORRELATED_EXPOSURE,
            threshold=MAX_CORRELATED_EXPOSURE_PER_TICKER,
            breach_action=BreachAction.BLOCK,
        )
        for ticker in sorted(tickers)
    ]


class CorrelatedGroupTracker:
    """Tracks current open-position counts per underlying ticker across
    ALL strategies — the cross-strategy shared-cap enforcement §2.3
    describes. Not persisted here (risk_gate.py owns wiring this to
    Postgres position state); this is the counting logic in isolation so
    it's independently testable."""

    def __init__(self, limits: list[RiskLimit] | None = None):
        self._limits: dict[str, RiskLimit] = {
            limit.scope_key: limit for limit in (limits or build_correlated_group_limits())
        }
        self._open_counts: dict[str, int] = {}

    def would_breach(self, tickers: list[str]) -> str | None:
        """Returns a rejection reason if opening a position touching all
        of `tickers` would push any of them past its correlated-group
        cap, else None."""
        for ticker in tickers:
            limit = self._limits.get(ticker)
            if limit is None:
                continue  # ticker outside the configured universe — no cap defined
            current = self._open_counts.get(ticker, 0)
            if current + 1 > limit.threshold:
                return f"correlated-group cap breached for {ticker}: {current + 1} > {limit.threshold}"
        return None

    def record_open(self, tickers: list[str]) -> None:
        for ticker in tickers:
            self._open_counts[ticker] = self._open_counts.get(ticker, 0) + 1

    def record_close(self, tickers: list[str]) -> None:
        for ticker in tickers:
            if ticker in self._open_counts:
                self._open_counts[ticker] = max(0, self._open_counts[ticker] - 1)

    def current_utilization(self, ticker: str) -> int:
        return self._open_counts.get(ticker, 0)
