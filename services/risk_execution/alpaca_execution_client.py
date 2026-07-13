"""Alpaca order-placement client for Risk & Execution.

Auth reused as-is from StatisticalArbitrageEngine/live_trader.py's
AlpacaClient (same `APCA-API-KEY-ID`/`APCA-API-SECRET-KEY` header pattern
already reused once in equities-ingest's read-only client) — proven, no
reason to change it. Rate limiting reuses common/ratelimit.py's token
bucket, same as equities-ingest, since live_trader.py never had real
backoff logic either (see apex-verify-repo-claims-before-porting memory).

**This is a deliberately separate client/credential scope from
equities-ingest's `AlpacaClient`.** ARCHITECTURE.md §1.4: Risk & Execution
is "the only service holding Alpaca...credentials for order entry."
equities-ingest's client only ever calls GET /v2/stocks/... (market data);
this one is the only place in the codebase that calls order-placement
endpoints. Keeping them as two separate classes in two separate services
(rather than one shared client both import) means a bug or compromise in
ingestion's dependency chain has no path to an order-placement credential
— the capability boundary is structural, not a convention to remember.

Order methods (`submit_order`, `cancel_all_orders`, `close_all_positions`,
`is_shortable`) are ported from live_trader.py's real, working
`AlpacaClient`, generalized from that file's market-on-close-specific
`submit_moc_order` into a general order type — StatArb's signals are
gated to a once-daily cadence (Phase 2), but CrossMarket/RegimeGatedTCN
signals aren't, so Risk & Execution needs to place orders throughout the
day, not just at the close.
"""

from __future__ import annotations

import logging

import aiohttp

from common.ratelimit import TokenBucket, request_with_backoff

logger = logging.getLogger(__name__)


class AlpacaExecutionClient:
    def __init__(self, api_key: str, api_secret: str, base_url: str, rate_limit_per_minute: int = 180):
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": api_secret,
        }
        self._base = base_url.rstrip("/")
        self._bucket = TokenBucket(rate=rate_limit_per_minute, per_seconds=60.0)
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "AlpacaExecutionClient":
        self._session = aiohttp.ClientSession(headers=self._headers)
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._session is not None:
            await self._session.close()

    async def get_account(self) -> dict:
        return await request_with_backoff(self._session, "GET", f"{self._base}/v2/account", bucket=self._bucket) or {}

    async def is_market_open(self) -> bool:
        clock = await request_with_backoff(self._session, "GET", f"{self._base}/v2/clock", bucket=self._bucket)
        return bool(clock and clock.get("is_open", False))

    async def get_positions(self) -> list[dict]:
        return await request_with_backoff(self._session, "GET", f"{self._base}/v2/positions", bucket=self._bucket) or []

    async def is_shortable(self, symbol: str) -> bool:
        asset = await request_with_backoff(self._session, "GET", f"{self._base}/v2/assets/{symbol}", bucket=self._bucket)
        return bool(asset and asset.get("shortable", False))

    async def submit_order(
        self,
        symbol: str,
        qty: float,
        side: str,  # "buy" | "sell"
        order_type: str = "market",
        time_in_force: str = "day",
        limit_price: float | None = None,
    ) -> dict | None:
        body = {
            "symbol": symbol,
            "qty": str(qty),
            "side": side,
            "type": order_type,
            "time_in_force": time_in_force,
        }
        if limit_price is not None:
            body["limit_price"] = str(limit_price)
        return await request_with_backoff(
            self._session, "POST", f"{self._base}/v2/orders", bucket=self._bucket, json=body
        )

    async def get_order(self, order_id: str) -> dict | None:
        """GET /v2/orders/{order_id} — polled by fills_poller.py for the
        order's terminal fill state (`status`, `filled_qty`,
        `filled_avg_price`). See that module's docstring for why REST
        polling was chosen over Alpaca's trade-updates WebSocket stream."""
        return await request_with_backoff(self._session, "GET", f"{self._base}/v2/orders/{order_id}", bucket=self._bucket)

    async def cancel_all_orders(self) -> None:
        await request_with_backoff(self._session, "DELETE", f"{self._base}/v2/orders", bucket=self._bucket)

    async def close_all_positions(self) -> None:
        """The drawdown circuit breaker's "go flat" action, per
        risk_manager.py's DrawdownMonitor reaching its hard limit."""
        await request_with_backoff(self._session, "DELETE", f"{self._base}/v2/positions", bucket=self._bucket)
