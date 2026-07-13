"""The K-Means market-regime classifier that ARCHITECTURE.md §3 refers to
("current regime label — written by the K-Means classifier consumer, read
by RegimeGatedTCNStrategy and the dashboard").

This is the component confirmed NOT to exist anywhere in the user's repos
(see apex-kmeans-regime-classifier-does-not-exist memory) — the original
mandate's "97.4% accuracy K-Means regime classifier" had no code behind
it. Built fresh here: real feature selection, a justified cluster count,
online (not batch) fitting, and no inherited accuracy figure — this module
has never been scored by anything, and isn't claimed to be.

**Feature selection.** Not per-market — this classifies the overall
prediction-market environment RegimeGatedTCNStrategy operates in, so the
three features are cross-sectional aggregates over every currently
tracked market, reusing the same per-market feature computation
common/tcn_pipeline.py already does (no re-derivation):
  - mean `prob_volatility` across markets — aggregate volatility
  - mean `spread_width` across markets — aggregate liquidity/dispersion
  - cross-sectional std of `implied_probability` across markets — how much
    markets currently disagree with each other (a "contested" proxy
    distinct from any single market's own volatility)

**Why k=3, and why online (not batch) fitting.** Three clusters, ranked
by the fitted centroids' volatility feature rather than a fixed index →
label mapping (online centroid indices aren't stable on their own — only
meaningful relative to each other, hence the ranking step in
`current_label`): "quiet" (lowest), "transitional" (middle), "volatile"
(highest) — mirroring the vocabulary of common/spread_model.py's rule-based
equity-side regimes (normal/trending/volatile/breakdown) for consistency,
without claiming the same rule-based logic (this one is genuinely learned,
not ported). Online (assign nearest, nudge that centroid toward the point with a fixed
learning rate — see `_update_clusters`'s docstring-comments for why a
decaying 1/count rate and identical-point seeding were each tried and
rejected during testing) rather than a batch fit-once, because there is no
historical Polymarket feature dataset to fit against yet — Phase 1
ingestion hasn't run in production. An online classifier becomes useful
from the first day of real data, and — like every other strategy — gets
re-justified over time by Validation's re-scoring cadence (Phase 3) rather
than trusted on a single initial fit.
"""

from __future__ import annotations

import logging

import numpy as np

from common.tcn_pipeline import FeatureBuffer, OrderBookSnapshot, compute_feature_row

logger = logging.getLogger(__name__)

N_CLUSTERS = 3
AGGREGATE_FEATURES = 3  # [mean_volatility, mean_spread_width, cross_sectional_prob_std]
MIN_MARKETS_FOR_AGGREGATE = 3  # cross-sectional std is meaningless over 1-2 markets
LABELS_BY_RANK = ["quiet", "transitional", "volatile"]
MIN_SEPARATION_RATIO = 3.0  # see current_label()'s docstring


class RegimeClassifier:
    def __init__(self, k: int = N_CLUSTERS):
        self.k = k
        self._market_buffers: dict[str, FeatureBuffer] = {}
        self._latest_vol: dict[str, float] = {}
        self._latest_spread_width: dict[str, float] = {}
        self._latest_prob: dict[str, float] = {}

        self._centroids: np.ndarray | None = None  # (k, AGGREGATE_FEATURES)
        self._seed_buffer: list[np.ndarray] = []
        self._cluster_counts = np.zeros(k, dtype=np.int64)
        self._current_cluster: int | None = None

    def ingest(self, market_id: str, snap: OrderBookSnapshot) -> None:
        buf = self._market_buffers.setdefault(market_id, FeatureBuffer())
        buf.update(snap)
        if not buf.is_ready():
            return

        row = compute_feature_row(snap, buf)
        self._latest_vol[market_id] = row.prob_volatility
        self._latest_spread_width[market_id] = row.spread_width
        self._latest_prob[market_id] = row.implied_probability

        if len(self._latest_vol) < MIN_MARKETS_FOR_AGGREGATE:
            return

        point = self._aggregate_point()
        self._update_clusters(point)

    def _aggregate_point(self) -> np.ndarray:
        mean_vol = float(np.mean(list(self._latest_vol.values())))
        mean_spread = float(np.mean(list(self._latest_spread_width.values())))
        prob_std = float(np.std(list(self._latest_prob.values())))
        return np.array([mean_vol, mean_spread, prob_std], dtype=np.float64)

    def _update_clusters(self, point: np.ndarray) -> None:
        if self._centroids is None:
            # Seed with the first k DISTINCT observed points, not k copies
            # of the same point with tiny jitter. Jittered-duplicate seeding
            # was tried first and failed in testing: with near-identical
            # starting centroids, argmin tie-breaking sends nearly every
            # early point to cluster 0, the other k-1 centroids never move,
            # and cluster 0 alone ends up tracking the data — one working
            # cluster, not k. Seeding from genuinely different early
            # observations gives every cluster a real starting position.
            self._seed_buffer.append(point)
            if len(self._seed_buffer) < self.k:
                return
            self._centroids = np.stack(self._seed_buffer[: self.k])
            self._seed_buffer = []

        distances = np.linalg.norm(self._centroids - point, axis=1)
        nearest = int(np.argmin(distances))

        self._cluster_counts[nearest] += 1
        # Fixed learning rate (EMA-style), not 1/count: a regime classifier
        # must keep adapting indefinitely — 1/count decays toward zero as
        # history accumulates, which freezes the dominant cluster and stops
        # it from ever tracking a genuine later regime shift. Tried first,
        # failed in testing for exactly this reason (a quiet-then-volatile
        # sequence reported "volatile" for both periods, because cluster 0's
        # centroid had frozen during the quiet period and volatile points
        # ended up nearest to a stale, never-updated centroid instead).
        learning_rate = 0.05
        self._centroids[nearest] += learning_rate * (point - self._centroids[nearest])

        self._current_cluster = nearest

    def current_label(self) -> str | None:
        """Ranks the fitted centroids by their volatility feature (index 0)
        ascending and returns the label for whichever cluster the most
        recent point was assigned to. None until enough markets and enough
        points have been observed to fit anything.

        **Separation gate, and why it's needed:** k-means always partitions
        data into exactly k groups, even when the data seen so far only
        contains one real regime — e.g. three consecutive "quiet" markets
        naturally differ from each other by small sampling noise, which is
        enough for k=3 to carve them into 3 clusters that are all still
        quiet in absolute terms, and naive rank-based labeling would call
        the largest of those three "volatile" even though nothing volatile
        has happened. Caught in testing: a quiet-only sequence reported
        "volatile" for the top-ranked (but still objectively tiny) cluster.
        Fix: only trust the rank ordering once the spread between the
        smallest and largest centroid's volatility feature is at least
        `MIN_SEPARATION_RATIO` — below that, the k clusters haven't
        actually differentiated into distinct regimes yet, so default to
        "quiet" rather than over-interpret noise as a regime label.
        """
        if self._centroids is None or self._current_cluster is None:
            return None

        vol_feature = self._centroids[:, 0]
        separation_ratio = vol_feature.max() / max(vol_feature.min(), 1e-8)
        if separation_ratio < MIN_SEPARATION_RATIO:
            return "quiet"

        order = np.argsort(vol_feature)
        rank_of_cluster = {cluster_idx: rank for rank, cluster_idx in enumerate(order)}
        rank = rank_of_cluster[self._current_cluster]

        if self.k == len(LABELS_BY_RANK):
            return LABELS_BY_RANK[rank]
        # generalize beyond k=3: first/last keep their labels, everything
        # in between is "transitional"
        if rank == 0:
            return "quiet"
        if rank == self.k - 1:
            return "volatile"
        return "transitional"

    @property
    def tracked_market_count(self) -> int:
        return len(self._latest_vol)


REGIME_REDIS_KEY = "regime:prediction_market"


async def publish_current_regime(redis_client, classifier: RegimeClassifier, key: str = REGIME_REDIS_KEY) -> None:
    """Thin publish glue — kept separate from the classifier itself so the
    classifier stays testable without a Redis dependency (see
    common/bus.py's EventBus for the same separation-of-concerns reasoning
    on the ingestion side)."""
    label = classifier.current_label()
    if label is None:
        return
    await redis_client.set(key, label)
