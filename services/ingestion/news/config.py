from __future__ import annotations

from common.config import BaseIngestionSettings


class NewsSettings(BaseIngestionSettings):
    news_api_key: str = ""
    # Queries this service tracks — one TF-IDF-scored batch of headlines per
    # query per cycle. Defaults are a macro/rates framing similar in spirit
    # to arbiter's SECTOR_MACRO_QUERIES, without copying its exact sector
    # list — that list was tuned for matching against Polymarket contract
    # question text, not for headline search relevance.
    news_queries: str = "Federal Reserve interest rates,US recession 2026,US equity market volatility"
    news_poll_interval_s: float = 600.0
    headlines_per_query: int = 10
    degraded_after_failures: int = 1
    down_after_failures: int = 3

    @property
    def queries(self) -> list[str]:
        return [q.strip() for q in self.news_queries.split(",") if q.strip()]
