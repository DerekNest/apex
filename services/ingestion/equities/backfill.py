"""Historical daily-bar backfill — Phase 6.

Closes the gap documented in README.md's "Known gaps" section and
validation/main.py's docstring: `validation/walk_forward.py` and
`statarb_fold_backtest.py` are real and tested, but need years of
historical daily OHLC bars to run against, and nothing in this codebase
populated that data before this module. `equities-ingest`'s main.py only
streams live quotes — it has no DB dependency and this doesn't change
that; this is a separate, on-demand batch job, not a new daemon.

Two modes, both idempotent (upsert on (symbol, bar_date), same pattern as
risk_execution/main.py's risk-limit sync):

- **Deep backfill** (default): pulls `--years` of history for every symbol.
  Run once to seed the table.
- **Incremental** (`--incremental`): pulls from the day after the latest
  bar already stored (per-symbol minimum, so a newly-added symbol still
  gets backfilled in the same run) through today. ARCHITECTURE.md §4 says
  StatArb pairs "re-fit/re-score nightly after market close" — that
  requires fresh bars landing daily, hence this mode. **Not wired to a
  cron/scheduler here** — no such scheduler exists anywhere in this
  codebase yet (validation/main.py only registers strategies, per its own
  docstring); building one is separate, larger work than a backfill job.
  Run this mode by hand or from an externally-managed cron for now.

**Adjustment**: pulls `adjustment="all"` (split + dividend adjusted) from
Alpaca — the equivalent of the original StatisticalArbitrageEngine's
yfinance `auto_adjust=True`, which its own data_pipeline.py docstring
justifies as "so our returns are economically accurate." An unadjusted
series would show a fake price shock on every split/ex-dividend date,
which would corrupt hedge-ratio/z-score estimation for exactly the pairs
this backfill exists to validate.

**Universe**: defaults to `EquitiesSettings.symbols` — the same 22 tickers
`equities-ingest` already streams live quotes for, which is also exactly
the fixed pair universe `statarb_fold_backtest.py` trades
(live_ranked_pairs.csv). The original repo's full pair_screener.py
universe is 101 tickers across 8 sectors (not the ~118/10 in the Phase 6
mandate — corrected after reading the actual file), but pair re-screening
itself was never ported into this codebase, so backfilling beyond the
tickers that can actually be traded today would be speculative. `--symbols`
overrides this if that changes.

**Delisted/renamed tickers**: none of the 22 current tickers are known to
have been delisted or renamed. Not special-cased — if a symbol comes back
with zero bars or an Alpaca error, it's logged loudly per-symbol and the
run continues for the rest, rather than either silently dropping it or
crashing the whole backfill.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from common.db import create_all, make_engine, make_session_factory
from common.logging import configure_logging
from validation.models import DailyBarRow

from .alpaca_client import AlpacaClient
from .config import EquitiesSettings

logger = logging.getLogger(__name__)

ADJUSTMENT = "all"
DEFAULT_YEARS = 6  # walk_forward's default fold needs 3yr minimum (2yr train
# + 1yr test); pulling well past that gives room for the anchored window to
# actually expand across multiple folds, not just barely produce one.


def _parse_bar_date(iso_ts: str) -> date:
    # Alpaca daily bars are timestamped at the session open in UTC
    # (e.g. "2023-01-03T05:00:00Z" for a US session) — taking just the
    # date portion is correct for daily bars specifically (would NOT be
    # correct for intraday timeframes, which this module doesn't handle).
    return datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).date()


def _rows_from_alpaca_bars(symbol: str, alpaca_bars: list[dict]) -> list[dict]:
    rows = []
    for bar in alpaca_bars:
        rows.append(
            {
                "symbol": symbol,
                "bar_date": _parse_bar_date(bar["t"]),
                "open": float(bar["o"]),
                "high": float(bar["h"]),
                "low": float(bar["l"]),
                "close": float(bar["c"]),
                "volume": float(bar["v"]),
                "adjustment": ADJUSTMENT,
            }
        )
    return rows


async def _upsert_bars(session_factory: async_sessionmaker, rows: list[dict]) -> int:
    if not rows:
        return 0
    async with session_factory() as session:
        for row in rows:
            stmt = (
                pg_insert(DailyBarRow)
                .values(**row)
                .on_conflict_do_update(
                    index_elements=["symbol", "bar_date"],
                    set_={
                        "open": row["open"],
                        "high": row["high"],
                        "low": row["low"],
                        "close": row["close"],
                        "volume": row["volume"],
                        "adjustment": row["adjustment"],
                    },
                )
            )
            await session.execute(stmt)
        await session.commit()
    return len(rows)


async def _earliest_latest_bar_date(session_factory: async_sessionmaker, symbols: list[str]) -> date | None:
    """The MINIMUM of each symbol's latest stored bar date. Used as the
    incremental start so a symbol with no history yet still gets backfilled
    in the same run — the tradeoff is that symbols already up to date get a
    few redundant bars re-fetched and upserted, which is harmless (upsert),
    just slightly wasteful. Returns None if no symbol has any data yet."""
    async with session_factory() as session:
        result = await session.execute(
            select(DailyBarRow.symbol, func.max(DailyBarRow.bar_date))
            .where(DailyBarRow.symbol.in_(symbols))
            .group_by(DailyBarRow.symbol)
        )
        latest_by_symbol = dict(result.all())
    if len(latest_by_symbol) < len(symbols):
        return None  # at least one symbol has zero history
    return min(latest_by_symbol.values())


async def run_backfill(
    settings: EquitiesSettings,
    symbols: list[str],
    start: date,
    end: date,
    session_factory: async_sessionmaker,
) -> dict[str, int]:
    """Fetches [start, end] daily bars for `symbols` and upserts them.
    Returns {symbol: rows_upserted}."""
    counts: dict[str, int] = {s: 0 for s in symbols}
    async with AlpacaClient(
        api_key=settings.alpaca_api_key,
        api_secret=settings.alpaca_api_secret,
        trading_base_url=settings.alpaca_trading_base_url,
        data_base_url=settings.alpaca_data_base_url,
        rate_limit_per_minute=settings.alpaca_rate_limit_per_minute,
    ) as client:
        bars_by_symbol = await client.get_bars(
            symbols, start.isoformat(), end.isoformat(), adjustment=ADJUSTMENT
        )
    for symbol in symbols:
        alpaca_bars = bars_by_symbol.get(symbol, [])
        if not alpaca_bars:
            logger.warning("no bars returned for %s in [%s, %s] — check symbol validity", symbol, start, end)
            continue
        rows = _rows_from_alpaca_bars(symbol, alpaca_bars)
        counts[symbol] = await _upsert_bars(session_factory, rows)
        logger.info("upserted %d bars for %s", counts[symbol], symbol)
    return counts


async def main_async(args: argparse.Namespace) -> None:
    configure_logging("equities-backfill")
    settings = EquitiesSettings()
    symbols = [s.strip().upper() for s in args.symbols.split(",")] if args.symbols else settings.symbols

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    await create_all(engine)

    today = datetime.now(timezone.utc).date()
    end = today - timedelta(days=1)  # yesterday: today's session may not be finalized/adjusted yet

    if args.incremental:
        latest = await _earliest_latest_bar_date(session_factory, symbols)
        if latest is None:
            logger.info("incremental mode requested but at least one symbol has no history — falling back to deep backfill for all symbols")
            start = end - timedelta(days=365 * args.years)
        else:
            start = latest + timedelta(days=1)
            if start > end:
                logger.info("already up to date (latest=%s) — nothing to do", latest)
                await engine.dispose()
                return
    else:
        start = end - timedelta(days=365 * args.years)

    logger.info("backfilling %d symbols from %s to %s (incremental=%s)", len(symbols), start, end, args.incremental)
    counts = await run_backfill(settings, symbols, start, end, session_factory)
    total = sum(counts.values())
    logger.info("backfill complete — %d total rows upserted across %d symbols", total, len(symbols))
    zero = [s for s, c in counts.items() if c == 0]
    if zero:
        logger.warning("symbols with zero bars upserted (investigate before trusting this data): %s", zero)

    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill historical daily OHLC bars from Alpaca into Postgres")
    parser.add_argument("--years", type=int, default=DEFAULT_YEARS, help="years of history for a deep backfill (default: %(default)s)")
    parser.add_argument("--incremental", action="store_true", help="top up from the latest stored bar instead of a full deep backfill")
    parser.add_argument("--symbols", type=str, default=None, help="comma-separated ticker override (default: EquitiesSettings.symbols)")
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
