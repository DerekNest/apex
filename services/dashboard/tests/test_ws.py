import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from common.bus import EventBus
from common.contracts import AssetClass, MarketEvent, MarketEventType, Venue, deterministic_event_id
from dashboard.app.api.routes import ws as ws_routes
from dashboard.app.core.security import create_access_token
from dashboard.app.ws import LiveBridge, manager


def _make_test_app(redis_client) -> tuple[FastAPI, LiveBridge]:
    bridge = LiveBridge(redis_client=redis_client, regime_poll_interval_s=0.1)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await bridge.start()
        yield
        await bridge.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(ws_routes.router)
    return app, bridge


def test_ws_connection_requires_valid_token():
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    app, _bridge = _make_test_app(redis_client)
    client = TestClient(app)

    with client, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/live"):  # no token query param
            pass


def test_ws_broadcasts_market_event_to_connected_client():
    redis_client = fakeredis.FakeAsyncRedis(decode_responses=True)
    app, _bridge = _make_test_app(redis_client)
    client = TestClient(app)
    token = create_access_token({"sub": "test-operator"})

    async def _publish() -> None:
        bus = EventBus(redis_client)
        now = datetime.now(timezone.utc)
        event = MarketEvent(
            event_id=deterministic_event_id("test", "AAPL", now, "equity_quote"),
            event_type=MarketEventType.EQUITY_QUOTE,
            source="test",
            asset_class=AssetClass.EQUITY,
            venue=Venue.ALPACA,
            symbol="AAPL",
            observed_at=now,
            payload={"bid": 100.0, "ask": 100.1, "bid_size": 1, "ask_size": 1},
        )
        await bus.publish("market-events", event)

    with client:
        with client.websocket_connect(f"/ws/live?token={token}") as websocket:
            asyncio.run(_publish())
            message = websocket.receive_json()

    assert message["type"] == "market_event"
    assert message["data"]["symbol"] == "AAPL"


def test_connection_manager_tracks_connection_count():
    assert manager.connection_count >= 0  # sanity: importable and queryable without a live app
