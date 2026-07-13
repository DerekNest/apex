"""Turns per-tick MarketEvents into daily close bars.

Shared by every strategy that needs a daily-resolution price series built
from an event-driven quote feed (StatArb's entry/exit state machine,
CrossMarket's latest-z-score check) — factored out rather than duplicated
once a second strategy needed the identical day-rollover bookkeeping.
"""

from __future__ import annotations

from collections import deque
from datetime import date

import pandas as pd

DEFAULT_BUFFER_MAXLEN = 300


class DailyBarAggregator:
    def __init__(self, buffer_maxlen: int = DEFAULT_BUFFER_MAXLEN):
        self._closes: dict[str, deque[tuple[date, float]]] = {}
        self._current_day: dict[str, date] = {}
        self._intraday_last_price: dict[str, float] = {}
        self._buffer_maxlen = buffer_maxlen

    def roll(self, symbol: str, day: date, price: float) -> date | None:
        """Feed one tick for `symbol`. Returns the day that just completed
        if this tick's date differs from the last-seen date for this
        symbol (i.e. a new trading day started, so the previous day's last
        price is now its close) — else None (still mid-day)."""
        if symbol not in self._current_day:
            self._current_day[symbol] = day
            self._intraday_last_price[symbol] = price
            self._closes.setdefault(symbol, deque(maxlen=self._buffer_maxlen))
            return None

        if day == self._current_day[symbol]:
            self._intraday_last_price[symbol] = price
            return None

        completed_day = self._current_day[symbol]
        self._closes[symbol].append((completed_day, self._intraday_last_price[symbol]))
        self._current_day[symbol] = day
        self._intraday_last_price[symbol] = price
        return completed_day

    def day_count(self, symbol: str) -> int:
        return len(self._closes.get(symbol, ()))

    def has_day(self, symbol: str, day: date) -> bool:
        return any(d == day for d, _ in self._closes.get(symbol, ()))

    def series(self, symbol: str) -> pd.Series:
        return pd.Series({d: p for d, p in self._closes.get(symbol, ())}).sort_index()
