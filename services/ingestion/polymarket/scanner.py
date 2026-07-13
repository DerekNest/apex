"""Polymarket scanner — ported close to verbatim from
arbiter/backend/scan_agent.py.

Kept because this one already had a real, proven backoff pattern (429 +
Retry-After header, exponential backoff on connection errors) — unlike the
Alpaca client, there was something genuine to reuse here (see
apex-verify-repo-claims-before-porting memory). Changes from the original:
- Dropped the `KalshiScanner` stub and the arbiter-specific docstring
  framing ("no llm calls" — that comment made sense next to Gemini-calling
  sibling modules in arbiter; here every ingestion module is LLM-free by
  construction, so it isn't a distinguishing note).
- `run_scan_cycle` now returns Polymarket markets only.
- Filter thresholds (price/volume/expiry/depth/tags) are unchanged from the
  arbiter version — these are calibrated qualification filters, not
  something Phase 1 has a reason to re-derive.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import time
from dataclasses import dataclass
from typing import List, Optional

import aiohttp
import pandas as pd

logger = logging.getLogger(__name__)

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

PRICE_MIN = 0.15
PRICE_MAX = 0.85
MIN_VOLUME_24H = 5_000
MIN_EXPIRY_HOURS = 24
DEPTH_FILTER_MIN_USD = 500
BOOK_FETCH_CONCURRENCY = 10
REQUEST_DELAY_S = 0.3
GAMMA_PAGE_SIZE = 100
MAX_MARKETS_PER_CYCLE = 200

ALLOWED_TAGS = {
    "politics", "crypto", "political", "cryptocurrency", "elections", "election",
    "economy", "economics", "finance", "financial", "federal reserve", "rates",
    "macro", "business", "markets", "trade", "tariffs", "recession", "inflation",
    "sports", "entertainment", "science", "technology", "world",
}


@dataclass
class BookSnapshot:
    best_bid: float
    best_ask: float
    bid_depth: float
    ask_depth: float
    volume_1h: float = 0.0
    last_trade_price: float = 0.0
    last_trade_size: float = 0.0
    trade_count_15m: float = 0.0


@dataclass
class MarketSnapshot:
    market_id: str
    platform: str
    question: str
    yes_price: float
    expiry_ts: float = 0.0
    yes_token_id: Optional[str] = None
    book: Optional[BookSnapshot] = None
    volume_24h: float = 0.0


async def _get_json(
    session: aiohttp.ClientSession,
    url: str,
    params: Optional[dict] = None,
    retries: int = 3,
) -> Optional[dict | list]:
    for attempt in range(retries):
        try:
            await asyncio.sleep(REQUEST_DELAY_S)
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 429:
                    wait = float(resp.headers.get("Retry-After", 2**attempt * 5))
                    logger.warning(f"rate limited on {url} — sleeping {wait:.0f}s")
                    await asyncio.sleep(wait)
                    continue
                if resp.status == 404:
                    return None
                if resp.status >= 400:
                    logger.warning(f"http {resp.status} on {url}")
                    return None
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            wait = 2**attempt
            logger.warning(f"request failed ({exc}) — retry {attempt + 1}/{retries} in {wait}s")
            await asyncio.sleep(wait)
    logger.error(f"all retries exhausted for {url}")
    return None


def _passes_price_filter(yes_price: float) -> bool:
    return PRICE_MIN <= yes_price <= PRICE_MAX


def _passes_volume_filter(volume_24h: float) -> bool:
    return volume_24h >= MIN_VOLUME_24H


def _passes_expiry_filter(expiry_ts: float) -> bool:
    return (expiry_ts - time.time()) / 3600.0 >= MIN_EXPIRY_HOURS


def _passes_category_filter(tags: list) -> bool:
    if not tags:
        return False
    return any(t.lower() in ALLOWED_TAGS for t in tags)


def _extract_tag_strings(m: dict) -> list:
    def _parse_raw(raw) -> list:
        if not raw:
            return []
        if isinstance(raw, str):
            try:
                raw = _json.loads(raw)
            except Exception:
                return [raw.lower()]
        result = []
        for t in raw:
            if isinstance(t, str):
                result.append(t.lower())
            elif isinstance(t, dict):
                label = t.get("label") or t.get("slug") or t.get("name") or ""
                if label:
                    result.append(label.lower())
        return result

    tags = _parse_raw(m.get("tags"))
    if tags:
        return tags

    events = m.get("events") or []
    if events and isinstance(events, list):
        event_tags = _parse_raw(events[0].get("tags"))
        if event_tags:
            return event_tags

    category = m.get("category") or ""
    if category:
        return [category.lower()]

    return []


def _depth_within_pct(bids: list, asks: list, yes_price: float, pct: float = 0.05) -> float:
    mid = yes_price
    lo = mid * (1 - pct)
    hi = mid * (1 + pct)
    depth = 0.0
    for level in bids:
        try:
            p, s = float(level["price"]), float(level["size"])
            if p >= lo:
                depth += p * s
        except (KeyError, ValueError):
            continue
    for level in asks:
        try:
            p, s = float(level["price"]), float(level["size"])
            if p <= hi:
                depth += p * s
        except (KeyError, ValueError):
            continue
    return depth


class PolymarketScanner:
    def __init__(self, session: aiohttp.ClientSession):
        self._session = session

    def _parse_market(self, m: dict) -> Optional[tuple["MarketSnapshot", float]]:
        try:
            raw_prices = m.get("outcomePrices")
            if not raw_prices:
                return None
            prices = _json.loads(raw_prices) if isinstance(raw_prices, str) else raw_prices
            yes_price = float(prices[0])
        except (ValueError, IndexError, TypeError):
            return None

        raw_token_ids = m.get("clobTokenIds")
        yes_token_id = None
        if raw_token_ids:
            try:
                token_ids = _json.loads(raw_token_ids) if isinstance(raw_token_ids, str) else raw_token_ids
                yes_token_id = str(token_ids[0]) if token_ids else None
            except Exception:
                pass

        expiry_str = m.get("endDate") or m.get("endDateIso")
        if not expiry_str:
            return None
        try:
            expiry_ts = pd.Timestamp(expiry_str).timestamp()
        except Exception:
            return None

        condition_id = m.get("conditionId") or m.get("id")
        if not condition_id:
            return None

        volume_24h = float(m.get("volume24hr") or m.get("volume") or 0)

        snap = MarketSnapshot(
            market_id=str(condition_id),
            platform="polymarket",
            question=m.get("question", ""),
            yes_price=yes_price,
            expiry_ts=expiry_ts,
            yes_token_id=yes_token_id,
            volume_24h=volume_24h,
        )
        return snap, volume_24h

    async def fetch_qualified(self) -> List[tuple["MarketSnapshot", float]]:
        qualified: List[tuple[MarketSnapshot, float]] = []
        offset = 0

        while len(qualified) < MAX_MARKETS_PER_CYCLE:
            data = await _get_json(
                self._session,
                f"{GAMMA_BASE}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "volume_num_min": MIN_VOLUME_24H,
                    "limit": GAMMA_PAGE_SIZE,
                    "offset": offset,
                },
            )
            if not data:
                break

            markets = data if isinstance(data, list) else data.get("markets", [])
            if not markets:
                break

            for m in markets:
                result = self._parse_market(m)
                if result is None:
                    continue
                snap, vol24h = result

                if not _passes_price_filter(snap.yes_price):
                    continue
                if not _passes_volume_filter(vol24h):
                    continue
                if not _passes_expiry_filter(snap.expiry_ts):
                    continue

                tag_strings = _extract_tag_strings(m)
                if tag_strings and not _passes_category_filter(tag_strings):
                    continue

                qualified.append((snap, vol24h))

            logger.debug(f"[SCAN] gamma offset={offset} — {len(qualified)} qualified")
            offset += GAMMA_PAGE_SIZE

            if markets:
                try:
                    last_vol = float(markets[-1].get("volume24hr") or 0)
                    if last_vol < MIN_VOLUME_24H:
                        break
                except (TypeError, ValueError):
                    pass

            if len(markets) < GAMMA_PAGE_SIZE:
                break

        logger.info(f"[SCAN] polymarket: {len(qualified)} passed pre-book filters")
        return qualified[:MAX_MARKETS_PER_CYCLE]

    async def _fetch_book_one(
        self,
        snap: MarketSnapshot,
        vol24h: float,
        semaphore: asyncio.Semaphore,
    ) -> Optional[BookSnapshot]:
        if not snap.yes_token_id:
            return None

        async with semaphore:
            data = await _get_json(self._session, f"{CLOB_BASE}/book", params={"token_id": snap.yes_token_id})

        if not data:
            return None

        bids = data.get("bids", [])
        asks = data.get("asks", [])
        if not bids or not asks:
            return None

        depth = _depth_within_pct(bids, asks, snap.yes_price, pct=0.05)
        if depth < DEPTH_FILTER_MIN_USD:
            logger.debug(f"[BOOK] {snap.market_id} depth=${depth:.0f} below ${DEPTH_FILTER_MIN_USD} — dropped")
            return None

        try:
            best_bid = float(bids[0]["price"])
            best_ask = float(asks[0]["price"])
            bid_depth = sum(float(b["size"]) for b in bids[:3])
            ask_depth = sum(float(a["size"]) for a in asks[:3])
        except (KeyError, ValueError, IndexError) as exc:
            logger.warning(f"[BOOK] parse error {snap.market_id}: {exc}")
            return None

        return BookSnapshot(
            best_bid=best_bid,
            best_ask=best_ask,
            bid_depth=bid_depth,
            ask_depth=ask_depth,
            volume_1h=vol24h / 24.0,
            last_trade_price=snap.yes_price,
        )

    async def enrich_with_books(self, pairs: List[tuple["MarketSnapshot", float]]) -> List[MarketSnapshot]:
        semaphore = asyncio.Semaphore(BOOK_FETCH_CONCURRENCY)
        books = await asyncio.gather(
            *[self._fetch_book_one(s, v, semaphore) for s, v in pairs],
            return_exceptions=True,
        )

        enriched: List[MarketSnapshot] = []
        for (snap, _), book in zip(pairs, books):
            if isinstance(book, Exception):
                logger.warning(f"[BOOK] exception for {snap.market_id}: {book}")
                continue
            if book is None:
                continue
            snap.book = book
            enriched.append(snap)

        logger.info(f"[SCAN] polymarket: {len(enriched)}/{len(pairs)} passed depth filter and book enrichment")
        return enriched


async def run_scan_cycle(scanner: PolymarketScanner) -> List[MarketSnapshot]:
    pairs = await scanner.fetch_qualified()
    markets = await scanner.enrich_with_books(pairs)
    logger.info(f"[SCAN] cycle complete — {len(markets)} qualified polymarket markets")
    return markets
