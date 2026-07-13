"""validation main — the piece of end-to-end wiring this service can
honestly provide right now.

Registers the three known strategies (idempotent — a strategy already
registered is left untouched, per StrategyRegistry.register's own
contract) so they're visible in the dashboard immediately once this and
signal_service are both running, then holds the process alive with a
periodic heartbeat log.

**What this deliberately does NOT do.** ARCHITECTURE.md §4 specs two
mechanisms this process should eventually run: a scheduled full walk-
forward re-validation, and a continuous decay-monitor check against
realized outcomes. Neither is wired into a loop here:

- The walk-forward scheduler (validation/walk_forward.py +
  validation/statarb_fold_backtest.py, both real and tested) needs years
  of historical daily OHLC bars to run against. Nothing in this codebase
  ingests that — equities-ingest streams *live* quotes only, there's no
  historical backfill job. Scheduling a walk-forward run against data
  that doesn't exist would either crash or silently do nothing useful;
  neither is better than not scheduling it and saying so.
- The decay monitor (validation/decay_monitor.py, real and tested) needs
  realized trade outcomes — fills. risk_execution/main.py doesn't produce
  any yet either (see that module's docstring: every signal that reaches
  execution today either isn't implemented, at Polymarket's clob, or gets
  rejected for missing equity stats before an order is ever placed) — so
  there is currently nothing genuine for a decay-monitor consumer loop to
  read.

Both are real, tested modules waiting for their actual data sources to
exist, not stubs — see services/README.md for what closes this gap
(historical-data backfill for the walk-forward path, real fills for the
decay-monitor path).
"""

from __future__ import annotations

import asyncio
import logging

from common.db import make_engine, make_session_factory
from common.logging import configure_logging

from .config import ValidationSettings
from .registry import StrategyRegistry

SOURCE = "validation"

# Avoids importing signal_service (a sibling service) just to get three
# string constants — the strategy_id values are the actual contract
# between services, and here they're just the registration keys, not a
# dependency on those classes' behavior.
STRATEGY_IDS = ("statarb", "cross_market", "regime_gated_tcn")

logger = logging.getLogger(__name__)


async def _register_strategies(registry: StrategyRegistry, settings: ValidationSettings) -> None:
    for strategy_id in STRATEGY_IDS:
        await registry.register(strategy_id, demotion_threshold=settings.demotion_threshold, promotion_threshold=settings.promotion_threshold)
        status = await registry.get_status(strategy_id)
        logger.info("strategy registered", extra={"strategy_id": strategy_id, "status": status.value if status else None})


async def run(settings: ValidationSettings) -> None:
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    registry = StrategyRegistry(session_factory, discord_webhook_url=settings.discord_webhook_url)

    await _register_strategies(registry, settings)

    logger.info(
        "validation running — heartbeat only, no walk-forward scheduler or decay-monitor "
        "consumer wired yet (see main.py's module docstring for why)"
    )
    while True:
        await asyncio.sleep(settings.heartbeat_interval_s)
        logger.debug("validation heartbeat")


def main() -> None:
    settings = ValidationSettings()
    configure_logging(SOURCE, settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
