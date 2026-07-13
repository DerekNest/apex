"""Async Alpaca client for equities-ingest.

Auth is reused as-is from StatisticalArbitrageEngine/live_trader.py's
AlpacaClient — the `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY` header pattern
is proven and there's no reason to change it. Everything else is new:

- live_trader.py's AlpacaClient is a bare synchronous `requests` wrapper
  with no retry/backoff/rate-limiting (`r.raise_for_status()` and nothing
  else) — see the ARCHITECTURE.md §5 correction and the
  apex-verify-repo-claims-before-porting memory. Rebuilt async here on top
  of common/ratelimit.py's token bucket + backoff.
- live_trader.py never called Alpaca's Market Data API at all (that repo
  sources prices from yfinance, only spot-checking against Alpaca) — the
  quotes endpoint here (`get_latest_quotes`) has no prior art to port.
- `get_bars` (Phase 6) is new too, for the same reason: live_trader.py has
  no historical-bars call to port. Reuses this client's existing session/
  bucket rather than a separate client class.
"""

from __future__ import annotations

import logging

import aiohttp

from common.ratelimit import TokenBucket, request_with_backoff

logger = logging.getLogger(__name__)


class AlpacaClient:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        trading_base_url: str,
        data_base_url: str,
        rate_limit_per_minute: int,
    ):
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": api_secret,
        }
        self._trading_base = trading_base_url.rstrip("/")
        self._data_base = data_base_url.rstrip("/")
        # one bucket shared across both hosts — Alpaca's documented limit is
        # per API key, not per host
        self._bucket = TokenBucket(rate=rate_limit_per_minute, per_seconds=60.0)
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "AlpacaClient":
        self._session = aiohttp.ClientSession(headers=self._headers)
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._session is not None:
            await self._session.close()

    async def is_market_open(self) -> bool:
        clock = await request_with_backoff(
            self._session, "GET", f"{self._trading_base}/v2/clock", bucket=self._bucket
        )
        return bool(clock and clock.get("is_open", False))

    async def get_latest_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """GET /v2/stocks/quotes/latest — multi-symbol latest quote snapshot.

        Returns {symbol: {"ap": ask_price, "bp": bid_price, "as": ask_size,
        "bs": bid_size, "t": iso_timestamp}, ...} for whichever symbols
        Alpaca had a quote for; missing symbols are simply absent from the
        response, not an error.
        """
        if not symbols:
            return {}
        body = await request_with_backoff(
            self._session,
            "GET",
            f"{self._data_base}/v2/stocks/quotes/latest",
            bucket=self._bucket,
            params={"symbols": ",".join(symbols)},
        )
        if not body:
            return {}
        return body.get("quotes", {})

    async def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Day",
        adjustment: str = "all",
    ) -> dict[str, list[dict]]:
        """GET /v2/stocks/bars — multi-symbol historical bars, paginated via
        `next_page_token`. `adjustment="all"` applies both split and
        dividend adjustment (Alpaca's equivalent of yfinance's
        `auto_adjust=True`, which the original StatisticalArbitrageEngine
        used "so our returns are economically accurate" — same reasoning
        applies to the cointegration/spread math here).

        Returns {symbol: [{"t": iso_ts, "o": .., "h": .., "l": .., "c": ..,
        "v": ..}, ...]} — Alpaca omits a symbol entirely if it has zero
        bars in the window rather than erroring, so a missing key means
        "no data," not necessarily a bad symbol.
        """
        if not symbols:
            return {}
        bars: dict[str, list[dict]] = {s: [] for s in symbols}
        page_token: str | None = None
        while True:
            params = {
                "symbols": ",".join(symbols),
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "adjustment": adjustment,
                "limit": 10000,
            }
            if page_token:
                params["page_token"] = page_token
            body = await request_with_backoff(
                self._session,
                "GET",
                f"{self._data_base}/v2/stocks/bars",
                bucket=self._bucket,
                params=params,
            )
            if not body:
                break
            for symbol, symbol_bars in (body.get("bars") or {}).items():
                bars.setdefault(symbol, []).extend(symbol_bars)
            page_token = body.get("next_page_token")
            if not page_token:
                break
        return bars
