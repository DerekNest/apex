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

    def seed(self, symbol: str, closes: list[tuple[date, float]]) -> None:
        """Pre-load stored daily closes (oldest first) so a strategy does
        not have to sit through `window` live trading days before its
        first decision, and does not lose its history on every restart.
        Call before any tick for `symbol` has been fed."""
        buf = self._closes.setdefault(symbol, deque(maxlen=self._buffer_maxlen))
        for day, price in sorted(closes):
            if not buf or day > buf[-1][0]:
                buf.append((day, float(price)))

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
        buf = self._closes[symbol]
        close = (completed_day, self._intraday_last_price[symbol])
        if buf and buf[-1][0] == completed_day:
            buf[-1] = close  # a seeded bar for the same day: the live close wins
        elif not buf or completed_day > buf[-1][0]:
            buf.append(close)
        self._current_day[symbol] = day
        self._intraday_last_price[symbol] = price
        return completed_day

    def day_count(self, symbol: str) -> int:
        return len(self._closes.get(symbol, ()))

    def has_day(self, symbol: str, day: date) -> bool:
        return any(d == day for d, _ in self._closes.get(symbol, ()))

    def series(self, symbol: str) -> pd.Series:
        return pd.Series({d: p for d, p in self._closes.get(symbol, ())}).sort_index()
