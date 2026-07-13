"""Loads DailyBarRow history from Postgres into the wide, date-indexed
`prices` DataFrame that `statarb_fold_backtest.make_statarb_fold_backtester`
expects (one column per ticker, one row per trading day) — the missing
link between backfill.py (writes rows) and the walk-forward harness
(reads a DataFrame, was only ever exercised against synthetic data before
Phase 6).
"""

from __future__ import annotations

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from validation.models import DailyBarRow


async def load_prices(session_factory: async_sessionmaker, symbols: list[str]) -> pd.DataFrame:
    """Returns a DataFrame indexed by trading date, one column per symbol,
    values = adjusted close. Only dates where EVERY requested symbol has a
    bar are kept (`dropna()`), matching the original walk_forward.py's
    assumption of an aligned, gap-free panel — a single missing bar for one
    symbol would otherwise silently misalign that day's spread calculation
    against every pair including it."""
    async with session_factory() as session:
        result = await session.execute(
            select(DailyBarRow.symbol, DailyBarRow.bar_date, DailyBarRow.close)
            .where(DailyBarRow.symbol.in_(symbols))
            .order_by(DailyBarRow.bar_date)
        )
        rows = result.all()

    if not rows:
        return pd.DataFrame(columns=symbols)

    df = pd.DataFrame(rows, columns=["symbol", "bar_date", "close"])
    wide = df.pivot(index="bar_date", columns="symbol", values="close")
    wide.index = pd.DatetimeIndex(wide.index)
    wide = wide.sort_index()
    return wide.dropna()
