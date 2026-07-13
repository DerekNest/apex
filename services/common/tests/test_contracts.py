from datetime import datetime, timezone

from common.contracts import (
    AssetClass,
    EquityQuotePayload,
    MarketEvent,
    MarketEventType,
    Venue,
    deterministic_event_id,
)


def test_deterministic_event_id_is_stable_for_identical_inputs():
    ts = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)
    a = deterministic_event_id("equities-ingest", "AAPL", ts, "equity_quote")
    b = deterministic_event_id("equities-ingest", "AAPL", ts, "equity_quote")
    assert a == b


def test_deterministic_event_id_differs_on_symbol():
    ts = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)
    a = deterministic_event_id("equities-ingest", "AAPL", ts, "equity_quote")
    b = deterministic_event_id("equities-ingest", "MSFT", ts, "equity_quote")
    assert a != b


def test_deterministic_event_id_differs_on_timestamp():
    ts1 = datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc)
    ts2 = datetime(2026, 7, 7, 12, 0, 1, tzinfo=timezone.utc)
    a = deterministic_event_id("equities-ingest", "AAPL", ts1, "equity_quote")
    b = deterministic_event_id("equities-ingest", "AAPL", ts2, "equity_quote")
    assert a != b


def test_market_event_round_trips_typed_payload():
    ts = datetime.now(timezone.utc)
    payload = EquityQuotePayload(bid=100.0, ask=100.5, bid_size=10, ask_size=12)
    event = MarketEvent(
        event_id=deterministic_event_id("equities-ingest", "AAPL", ts, "equity_quote"),
        event_type=MarketEventType.EQUITY_QUOTE,
        source="equities-ingest",
        asset_class=AssetClass.EQUITY,
        venue=Venue.ALPACA,
        symbol="AAPL",
        observed_at=ts,
        payload=payload.model_dump(mode="json"),
    )
    restored = EquityQuotePayload.model_validate(event.payload)
    assert restored == payload

    round_tripped = MarketEvent.model_validate_json(event.model_dump_json())
    assert round_tripped == event
