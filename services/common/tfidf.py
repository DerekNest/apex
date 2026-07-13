"""TF-IDF cosine-similarity engine — algorithm ported verbatim from
arbiter/backend/semantic.py (tokenize → TF-IDF weight → cosine similarity;
same math, no LLM anywhere in this module).

The original's module-level global mutable index (`POLYMARKET_CACHE`,
`_tfidf_matrix`) is replaced with a small `TfidfIndex` class: arbiter used
one long-lived global index refreshed periodically for one Polymarket
contract cache, whereas each caller here needs a fresh index scored per
query batch. That's an adaptation to a different calling pattern, not a
re-derivation of the scoring math.

Lives in `common/` because it's shared by two callers: `news-ingest`
(scoring headlines against a query) and `signal`'s `CrossMarketStrategy`
(scoring Polymarket contract questions against a sector query — the same
job `polymarket.py`'s `get_market_odds` did in arbiter, minus the Gemini
step that used to build the query text).
"""

from __future__ import annotations

import math
import re


def _tokenize(text: str) -> list[str]:
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", "", text)
    return text.split()


class TfidfIndex:
    def __init__(self, docs: list[str]):
        tokenized = [_tokenize(doc) for doc in docs]
        n = len(docs)

        df: dict[str, int] = {}
        for tokens in tokenized:
            for term in set(tokens):
                df[term] = df.get(term, 0) + 1
        self._idf = {term: math.log((n + 1) / (count + 1)) + 1 for term, count in df.items()}

        self._matrix: list[dict[str, float]] = []
        for tokens in tokenized:
            tf: dict[str, float] = {}
            for term in tokens:
                tf[term] = tf.get(term, 0) + 1
            total = len(tokens) if tokens else 1
            vec = {term: (count / total) * self._idf.get(term, 1.0) for term, count in tf.items()}
            self._matrix.append(vec)

    def _vectorize_query(self, query: str) -> dict[str, float]:
        tokens = _tokenize(query)
        tf: dict[str, float] = {}
        for term in tokens:
            tf[term] = tf.get(term, 0) + 1
        total = len(tokens) if tokens else 1
        return {term: (count / total) * self._idf.get(term, 1.0) for term, count in tf.items()}

    @staticmethod
    def _cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
        dot = sum(vec_a.get(t, 0) * vec_b.get(t, 0) for t in vec_b)
        norm_a = math.sqrt(sum(v**2 for v in vec_a.values()))
        norm_b = math.sqrt(sum(v**2 for v in vec_b.values()))
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)

    def score(self, query: str) -> list[float]:
        """Cosine similarity of `query` against every doc in the index, in
        the original doc order."""
        query_vec = self._vectorize_query(query)
        return [self._cosine_similarity(query_vec, doc_vec) for doc_vec in self._matrix]
