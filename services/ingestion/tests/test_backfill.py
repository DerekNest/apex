from datetime import date

from ingestion.equities.backfill import (
    _earliest_latest_bar_date,
    _parse_bar_date,
    _rows_from_alpaca_bars,
    _upsert_bars,
)
from validation.models import DailyBarRow


def test_parse_bar_date_takes_date_portion_of_session_open_timestamp():
    assert _parse_bar_date("2023-01-03T05:00:00Z") == date(2023, 1, 3)


def test_rows_from_alpaca_bars_converts_fields():
    alpaca_bars = [{"t": "2023-01-03T05:00:00Z", "o": 100.1, "h": 101.5, "l": 99.0, "c": 100.9, "v": 12345}]
    rows = _rows_from_alpaca_bars("GS", alpaca_bars)
    assert rows == [
        {
            "symbol": "GS",
            "bar_date": date(2023, 1, 3),
            "open": 100.1,
            "high": 101.5,
            "low": 99.0,
            "close": 100.9,
            "volume": 12345.0,
            "adjustment": "all",
        }
    ]


async def test_upsert_bars_is_idempotent(session_factory):
    rows = [
        {"symbol": "GS", "bar_date": date(2024, 1, 2), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 100.0, "adjustment": "all"}
    ]
    await _upsert_bars(session_factory, rows)
    await _upsert_bars(session_factory, rows)  # run twice — must not duplicate or error

    from sqlalchemy import select

    async with session_factory() as session:
        result = await session.execute(
            select(DailyBarRow).where(DailyBarRow.symbol == "GS", DailyBarRow.bar_date == date(2024, 1, 2))
        )
        stored = result.scalars().all()
    assert len(stored) == 1
    assert stored[0].close == 1.5


async def test_upsert_bars_updates_on_conflict(session_factory):
    row = {"symbol": "GS", "bar_date": date(2024, 1, 2), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 100.0, "adjustment": "all"}
    await _upsert_bars(session_factory, [row])
    corrected = {**row, "close": 1.75, "volume": 200.0}
    await _upsert_bars(session_factory, [corrected])

    from sqlalchemy import select

    async with session_factory() as session:
        result = await session.execute(
            select(DailyBarRow).where(DailyBarRow.symbol == "GS", DailyBarRow.bar_date == date(2024, 1, 2))
        )
        stored = result.scalars().one()
    assert stored.close == 1.75
    assert stored.volume == 200.0


async def test_earliest_latest_bar_date_is_min_across_symbols(session_factory):
    async with session_factory() as session:
        session.add_all(
            [
                DailyBarRow(symbol="GS", bar_date=date(2024, 1, 5), open=1, high=1, low=1, close=1, volume=1, adjustment="all"),
                DailyBarRow(symbol="C", bar_date=date(2024, 1, 3), open=1, high=1, low=1, close=1, volume=1, adjustment="all"),
            ]
        )
        await session.commit()

    latest = await _earliest_latest_bar_date(session_factory, ["GS", "C"])
    assert latest == date(2024, 1, 3)


async def test_earliest_latest_bar_date_none_when_a_symbol_has_no_history(session_factory):
    async with session_factory() as session:
        session.add(DailyBarRow(symbol="GS", bar_date=date(2024, 1, 5), open=1, high=1, low=1, close=1, volume=1, adjustment="all"))
        await session.commit()

    latest = await _earliest_latest_bar_date(session_factory, ["GS", "C"])
    assert latest is None
