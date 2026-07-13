from datetime import date

from validation.bars_loader import load_prices
from validation.models import DailyBarRow


async def _insert_bar(session_factory, symbol, bar_date, close):
    async with session_factory() as session:
        session.add(
            DailyBarRow(
                symbol=symbol, bar_date=bar_date, open=close, high=close, low=close, close=close, volume=1000.0, adjustment="all"
            )
        )
        await session.commit()


async def test_load_prices_pivots_to_wide_frame(session_factory):
    await _insert_bar(session_factory, "GS", date(2024, 1, 2), 100.0)
    await _insert_bar(session_factory, "GS", date(2024, 1, 3), 101.0)
    await _insert_bar(session_factory, "C", date(2024, 1, 2), 50.0)
    await _insert_bar(session_factory, "C", date(2024, 1, 3), 51.0)

    prices = await load_prices(session_factory, ["GS", "C"])

    assert list(prices.columns) == ["C", "GS"] or list(prices.columns) == ["GS", "C"]
    assert len(prices) == 2
    assert prices.loc["2024-01-02", "GS"] == 100.0
    assert prices.loc["2024-01-03", "C"] == 51.0


async def test_load_prices_drops_dates_missing_any_symbol(session_factory):
    # GS has a bar on 01-04 that C is missing — that date must be dropped
    # entirely rather than left as a NaN that would silently corrupt a
    # downstream spread calculation.
    await _insert_bar(session_factory, "GS", date(2024, 1, 2), 100.0)
    await _insert_bar(session_factory, "C", date(2024, 1, 2), 50.0)
    await _insert_bar(session_factory, "GS", date(2024, 1, 4), 102.0)

    prices = await load_prices(session_factory, ["GS", "C"])

    assert len(prices) == 1
    assert prices.index[0].date() == date(2024, 1, 2)


async def test_load_prices_empty_when_no_data(session_factory):
    prices = await load_prices(session_factory, ["GS", "C"])
    assert prices.empty
