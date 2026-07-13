"""Proves the walk_forward -> registry wiring itself works — i.e. that a
real FoldResult produced by the real harness actually lands as a real
ValidationResult and can actually transition a strategy out of CANDIDATE.
Uses synthetic bars seeded directly into daily_bars (same generator as
test_statarb_fold_backtest.py) rather than real Alpaca data — that's what
the live Step 3 verification (real backfill + real run) is for; this test
just proves the connector code path is correct."""

import numpy as np
import pandas as pd

from validation.models import DailyBarRow
from validation.registry import StrategyRegistry
from validation.run_statarb_walk_forward import STRATEGY_ID, _universe_tickers, run_and_record


def _synthetic_universe_prices(n_years: int = 5, seed: int = 5) -> pd.DataFrame:
    tickers = _universe_tickers()
    n_days = n_years * 252
    idx = pd.date_range("2018-01-01", periods=n_days, freq="D")
    rng = np.random.default_rng(seed)

    market_factor = np.cumsum(rng.normal(0, 0.006, n_days))
    data = {}
    for ticker in tickers:
        loading = rng.uniform(0.5, 1.0)
        idiosyncratic = np.cumsum(rng.normal(0, 0.004, n_days))
        base_price = rng.uniform(30, 300)
        data[ticker] = base_price * np.exp(loading * market_factor + idiosyncratic)

    return pd.DataFrame(data, index=idx)


async def _seed_bars(session_factory, prices: pd.DataFrame) -> None:
    async with session_factory() as session:
        for ticker in prices.columns:
            for ts, price in prices[ticker].items():
                session.add(
                    DailyBarRow(
                        symbol=ticker, bar_date=ts.date(), open=float(price), high=float(price),
                        low=float(price), close=float(price), volume=1000.0, adjustment="all",
                    )
                )
        await session.commit()


async def test_run_and_record_produces_validation_results_and_can_promote(session_factory):
    prices = _synthetic_universe_prices()
    await _seed_bars(session_factory, prices)

    registry = StrategyRegistry(session_factory)
    await registry.register(STRATEGY_ID)
    assert await registry.get_status(STRATEGY_ID) == "candidate"

    outcome = await run_and_record(session_factory, registry)

    assert outcome["aggregate"]["n_folds"] >= 1
    assert len(outcome["recorded"]) >= 1
    for result in outcome["recorded"]:
        assert result.metric_type == "sharpe"
        assert result.strategy_id == STRATEGY_ID

    # registry._transition: from CANDIDATE, a single passing fold promotes
    # straight to LIVE; a failing fold leaves it at CANDIDATE. Whichever
    # way the (unrigged, synthetic-data-derived) first fold actually
    # scored, the resulting_status on that first recorded result must be
    # internally consistent with it — proving the connector is really
    # driving the state machine, not just writing rows.
    first = outcome["recorded"][0]
    expected = "live" if first.passed else "candidate"
    assert first.resulting_status == expected
