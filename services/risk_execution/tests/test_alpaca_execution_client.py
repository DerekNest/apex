import pytest
from aiohttp import web

from risk_execution.alpaca_execution_client import AlpacaExecutionClient


async def _client_against(aiohttp_client, app) -> AlpacaExecutionClient:
    # `aiohttp_client(app)` spins up a real local test server and hands
    # back a TestClient bound to it. Rather than reuse that TestClient's
    # own session (which has no auth headers attached), open the
    # AlpacaExecutionClient's own session against the same server address
    # — `__aenter__` is what actually attaches the APCA-* headers, so
    # skipping it silently drops header verification from every test.
    test_client = await aiohttp_client(app)
    client = AlpacaExecutionClient(api_key="k", api_secret="s", base_url=str(test_client.make_url("")).rstrip("/"))
    await client.__aenter__()
    return client


async def test_submit_order_posts_expected_body(aiohttp_client):
    captured = {}

    async def handler(request):
        captured["body"] = await request.json()
        captured["headers"] = dict(request.headers)
        return web.json_response({"id": "order-1", "status": "accepted"})

    app = web.Application()
    app.router.add_post("/v2/orders", handler)
    client = await _client_against(aiohttp_client, app)

    result = await client.submit_order(symbol="GS", qty=10, side="sell")

    assert result == {"id": "order-1", "status": "accepted"}
    assert captured["body"] == {"symbol": "GS", "qty": "10", "side": "sell", "type": "market", "time_in_force": "day"}
    assert captured["headers"]["APCA-API-KEY-ID"] == "k"
    assert captured["headers"]["APCA-API-SECRET-KEY"] == "s"


async def test_submit_order_includes_limit_price_when_given(aiohttp_client):
    captured = {}

    async def handler(request):
        captured["body"] = await request.json()
        return web.json_response({"id": "order-2"})

    app = web.Application()
    app.router.add_post("/v2/orders", handler)
    client = await _client_against(aiohttp_client, app)

    await client.submit_order(symbol="C", qty=5, side="buy", order_type="limit", limit_price=61.5)
    assert captured["body"]["limit_price"] == "61.5"
    assert captured["body"]["type"] == "limit"


async def test_get_positions_returns_list(aiohttp_client):
    async def handler(request):
        return web.json_response([{"symbol": "GS", "qty": "10"}])

    app = web.Application()
    app.router.add_get("/v2/positions", handler)
    client = await _client_against(aiohttp_client, app)

    positions = await client.get_positions()
    assert positions == [{"symbol": "GS", "qty": "10"}]


async def test_is_shortable_reads_asset_flag(aiohttp_client):
    async def handler(request):
        return web.json_response({"symbol": "GS", "shortable": True})

    app = web.Application()
    app.router.add_get("/v2/assets/GS", handler)
    client = await _client_against(aiohttp_client, app)

    assert await client.is_shortable("GS") is True


async def test_close_all_positions_calls_delete(aiohttp_client):
    called = {"count": 0}

    async def handler(request):
        called["count"] += 1
        return web.json_response([])

    app = web.Application()
    app.router.add_delete("/v2/positions", handler)
    client = await _client_against(aiohttp_client, app)

    await client.close_all_positions()
    assert called["count"] == 1


async def test_get_order_returns_fill_fields(aiohttp_client):
    async def handler(request):
        return web.json_response({"id": "order-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "123.45", "side": "buy"})

    app = web.Application()
    app.router.add_get("/v2/orders/order-1", handler)
    client = await _client_against(aiohttp_client, app)

    order = await client.get_order("order-1")
    assert order["status"] == "filled"
    assert order["filled_avg_price"] == "123.45"
