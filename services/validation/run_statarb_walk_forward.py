"""Runs the real StatArb walk-forward harness against backfilled bars and
forwards each fold's result into StrategyRegistry — the connector that
didn't exist before Phase 6 (walk_forward.py and statarb_fold_backtest.py
were real and tested, but nothing called them with real data and fed the
output to the registry the way decay_monitor.check_and_record_decay does
for the live-decay mechanism).

**SHARPE_PASS_THRESHOLD is a first-cut policy default, not a value found
anywhere in this codebase.** ARCHITECTURE.md §1.3/§4 establish THAT
Validation scores strategies and THAT there's a pass/fail threshold, but
never pins a number — and grepping the whole repo for an existing Sharpe
threshold turns up nothing (every test picks an arbitrary value ad hoc).
1.0 is chosen loosely off the original StatisticalArbitrageEngine
README's ~1.47 mean OOS Sharpe (comfortably above 1.0, so a real passing
run should clear it) without claiming 1.0 itself is validated policy. This
is exactly the kind of number ARCHITECTURE.md §4 says should be "a config
value, not hardcoded" once real data justifies tuning it — flagged here
rather than silently presented as settled.

Run as a one-off script (no scheduler wired — see backfill.py's docstring
on why the nightly cadence isn't automated yet):

    python -m validation.run_statarb_walk_forward
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from common.logging import configure_logging
from validation.config import ValidationSettings
from validation.models import DailyBarRow  # noqa: F401 — ensures table is registered on Base.metadata
from validation.registry import StrategyRegistry
from validation.statarb_fold_backtest import DEFAULT_PAIRS_CSV, make_statarb_fold_backtester
from validation.walk_forward import run_walk_forward

logger = logging.getLogger(__name__)

STRATEGY_ID = "statarb"
SHARPE_PASS_THRESHOLD = 1.0


def _universe_tickers() -> list[str]:
    import csv

    tickers = set()
    with open(DEFAULT_PAIRS_CSV, newline="") as f:
        for row in csv.DictReader(f):
            tickers.add(row["ticker_y"])
            tickers.add(row["ticker_x"])
    return sorted(tickers)


async def run_and_record(session_factory, registry: StrategyRegistry) -> dict:
    from validation.bars_loader import load_prices

    symbols = _universe_tickers()
    prices = await load_prices(session_factory, symbols)
    logger.info("loaded %d trading days x %d symbols from daily_bars", len(prices), len(prices.columns))

    if prices.empty:
        raise RuntimeError("daily_bars has no aligned history for the StatArb universe — run backfill.py first")

    fold_backtester = make_statarb_fold_backtester(prices)
    wf_result = run_walk_forward(prices.index, fold_backtester)

    recorded = []
    for fold in wf_result["fold_results"]:
        if fold.n_trades == 0:
            logger.warning("fold %d produced zero trades — skipping (not recorded as a scored ValidationResult)", fold.fold)
            continue
        window_start = datetime.fromisoformat(fold.test_start).replace(tzinfo=timezone.utc)
        window_end = datetime.fromisoformat(fold.test_end).replace(tzinfo=timezone.utc)
        result = await registry.record_validation_result(
            STRATEGY_ID, window_start, window_end, fold.metric_type, fold.metric_value, SHARPE_PASS_THRESHOLD
        )
        recorded.append(result)
        logger.info(
            "fold %d [%s -> %s]: sharpe=%.3f n_trades=%d passed=%s -> status=%s",
            fold.fold, fold.test_start, fold.test_end, fold.metric_value, fold.n_trades,
            result.passed, result.resulting_status,
        )

    return {"aggregate": wf_result["aggregate"], "recorded": recorded}


async def main_async() -> None:
    configure_logging("statarb-walk-forward")
    settings = ValidationSettings()

    from common.db import make_engine, make_session_factory

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    registry = StrategyRegistry(session_factory)

    await registry.register(STRATEGY_ID)
    outcome = await run_and_record(session_factory, registry)

    logger.info("aggregate: %s", outcome["aggregate"])
    final_status = await registry.get_status(STRATEGY_ID)
    logger.info("%s final status: %s", STRATEGY_ID, final_status)

    await engine.dispose()


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
