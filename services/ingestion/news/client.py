"""Headline fetching — ported from arbiter/backend/news.py's
`_fetch_headlines`.

`news.py`'s `_summarize()` step (Gemini Flash compressing headlines into a
structured sentiment/theme summary) is deliberately NOT ported: it's a paid
LLM call, which conflicts with the mandate's "no paid LLM calls anywhere in
this build" constraint (see apex-verify-repo-claims-before-porting memory —
this is the second Arbiter-adjacent module found to have an LLM call baked
in, after the semantic-search tool docstring's Gemini references). What's
left is the genuine, LLM-free part: fetching real headlines from
newsapi.org. Relevance scoring downstream is TF-IDF cosine similarity
(news/tfidf.py), not an LLM-synthesized summary.
"""

from __future__ import annotations

import logging

import aiohttp

logger = logging.getLogger(__name__)

NEWS_ENDPOINT = "https://newsapi.org/v2/everything"


async def fetch_headlines(
    session: aiohttp.ClientSession, api_key: str, query: str, page_size: int = 10
) -> list[dict]:
    """Returns [{"title": str, "published_at": str | None}, ...], newest
    first. Empty list if no API key is configured or the request fails —
    callers treat an empty result as "nothing this cycle", not on its own
    as a feed-down condition (a slow news day is not an outage).
    """
    if not api_key:
        return []
    try:
        async with session.get(
            NEWS_ENDPOINT,
            params={
                "q": query,
                "pageSize": page_size,
                "sortBy": "publishedAt",
                "language": "en",
                "apiKey": api_key,
            },
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                logger.warning("newsapi returned %d for query=%r", resp.status, query)
                return []
            body = await resp.json(content_type=None)
    except Exception as exc:
        logger.warning("newsapi fetch failed for query=%r: %s", query, exc)
        return []

    articles = body.get("articles", [])
    return [{"title": a["title"], "published_at": a.get("publishedAt")} for a in articles if a.get("title")]
