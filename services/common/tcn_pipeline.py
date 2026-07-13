"""Feature engineering for the TCN — ported from
projectChronos/data_pipeline.py. All 12 features and the normalization/
windowing pipeline are ported verbatim (pure deterministic math, no LLM
anywhere in the original either). `BatchPipeline` and `get_batch_tensor`
(training-only, multi-window sampling) are not ported — nothing in this
build trains the model, only runs inference against the shipped checkpoint.

**Known feature gap, not ported around:** `compute_trade_intensity` needs
`trade_count` (trades in the last 15 min) and `compute_vwap_deviation`
needs a trade price/size history. `polymarket-ingest`'s scanner
(services/ingestion/polymarket/scanner.py) does not currently populate
`trade_count_15m` or `last_trade_size` from Polymarket's CLOB book endpoint
— it only fetches order-book depth, not recent trade history. So features
[6] (trade_intensity) and [9] (vwap_deviation) are structurally zero until
polymarket-ingest is extended to also poll a trades endpoint. Documented
here rather than silently worked around: the online normalizer adapts (a
constant-zero input channel just gets ~zero variance), so the model
doesn't crash or misbehave, it's just missing two of its twelve inputs.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Optional

import numpy as np
import torch

from common.contracts import MarketEvent

logger = logging.getLogger(__name__)


@dataclass
class OrderBookSnapshot:
    timestamp: float
    best_bid: float
    best_ask: float
    bid_depth: float
    ask_depth: float
    volume_1h: float
    trade_count: float
    last_trade_price: float
    last_trade_size: float
    expiry_ts: float


@dataclass
class FeatureRow:
    implied_probability: float
    spread_width: float
    order_book_imbalance: float
    volume_1h: float
    time_to_expiry: float
    prob_volatility: float
    trade_intensity: float
    price_momentum: float
    depth_at_best: float
    vwap_deviation: float
    mean_reversion_signal: float
    resolution_proximity: float

    def to_array(self) -> np.ndarray:
        return np.array(
            [
                self.implied_probability,
                self.spread_width,
                self.order_book_imbalance,
                self.volume_1h,
                self.time_to_expiry,
                self.prob_volatility,
                self.trade_intensity,
                self.price_momentum,
                self.depth_at_best,
                self.vwap_deviation,
                self.mean_reversion_signal,
                self.resolution_proximity,
            ],
            dtype=np.float32,
        )


def compute_implied_probability(bid: float, ask: float) -> float:
    return (bid + ask) / 2.0


def compute_spread_width(bid: float, ask: float) -> float:
    mid = (bid + ask) / 2.0
    if mid < 1e-6:
        return 0.0
    return (ask - bid) / mid


def compute_order_book_imbalance(bid_depth: float, ask_depth: float) -> float:
    total = bid_depth + ask_depth
    if total < 1e-6:
        return 0.0
    return (bid_depth - ask_depth) / total


def compute_volume_log(volume_1h: float) -> float:
    return float(np.log1p(max(volume_1h, 0.0)))


def compute_time_to_expiry(current_ts: float, expiry_ts: float) -> float:
    days_remaining = max((expiry_ts - current_ts) / 86400.0, 0.0)
    return float(np.exp(-0.1 * days_remaining))


def compute_prob_volatility(prob_history: deque) -> float:
    if len(prob_history) < 2:
        return 0.0
    return float(np.std(list(prob_history)))


def compute_trade_intensity(trade_count: float, window_minutes: float = 15.0) -> float:
    return trade_count / max(window_minutes, 1e-6)


def compute_price_momentum(prob_history: deque, lookback: int = 10) -> float:
    hist = list(prob_history)
    if len(hist) < lookback + 1:
        return 0.0
    return (hist[-1] - hist[-lookback - 1]) / lookback


def compute_depth_at_best(bid_depth: float, ask_depth: float) -> float:
    return float(np.log1p(max(bid_depth + ask_depth, 0.0)))


def compute_vwap_deviation(current_mid: float, trade_price_history: deque, trade_size_history: deque) -> float:
    prices = list(trade_price_history)
    sizes = list(trade_size_history)
    if not prices or sum(sizes) < 1e-6:
        return 0.0
    vwap = sum(p * s for p, s in zip(prices, sizes)) / sum(sizes)
    return (current_mid - vwap) / max(vwap, 1e-6)


def compute_mean_reversion_signal(prob_history: deque, window: int = 60) -> float:
    hist = list(prob_history)[-window:]
    if len(hist) < 2:
        return 0.0
    mu = np.mean(hist)
    sig = np.std(hist)
    if sig < 1e-8:
        return 0.0
    return float((hist[-1] - mu) / sig)


def compute_resolution_proximity(implied_prob: float) -> float:
    return 2.0 * abs(implied_prob - 0.5)


class FeatureBuffer:
    WINDOW_MAX = 64

    def __init__(self):
        self.prob_history: deque = deque(maxlen=self.WINDOW_MAX)
        self.trade_price_history: deque = deque(maxlen=self.WINDOW_MAX)
        self.trade_size_history: deque = deque(maxlen=self.WINDOW_MAX)

    def update(self, snap: OrderBookSnapshot) -> None:
        mid = compute_implied_probability(snap.best_bid, snap.best_ask)
        self.prob_history.append(mid)
        if snap.last_trade_size > 0:
            self.trade_price_history.append(snap.last_trade_price)
            self.trade_size_history.append(snap.last_trade_size)

    def is_ready(self) -> bool:
        return len(self.prob_history) >= 11


def compute_feature_row(snap: OrderBookSnapshot, buf: FeatureBuffer) -> FeatureRow:
    mid = compute_implied_probability(snap.best_bid, snap.best_ask)

    return FeatureRow(
        implied_probability=mid,
        spread_width=compute_spread_width(snap.best_bid, snap.best_ask),
        order_book_imbalance=compute_order_book_imbalance(snap.bid_depth, snap.ask_depth),
        volume_1h=compute_volume_log(snap.volume_1h),
        time_to_expiry=compute_time_to_expiry(snap.timestamp, snap.expiry_ts),
        prob_volatility=compute_prob_volatility(buf.prob_history),
        trade_intensity=compute_trade_intensity(snap.trade_count),
        price_momentum=compute_price_momentum(buf.prob_history),
        depth_at_best=compute_depth_at_best(snap.bid_depth, snap.ask_depth),
        vwap_deviation=compute_vwap_deviation(mid, buf.trade_price_history, buf.trade_size_history),
        mean_reversion_signal=compute_mean_reversion_signal(buf.prob_history),
        resolution_proximity=compute_resolution_proximity(mid),
    )


def forward_fill(matrix: np.ndarray) -> np.ndarray:
    result = matrix.copy()
    T, F = result.shape

    for f in range(F):
        col = result[:, f]
        valid_mask = ~np.isnan(col)
        if not valid_mask.any():
            col[:] = 0.0
            continue

        first_valid = np.argmax(valid_mask)
        col[:first_valid] = col[first_valid]

        for t in range(1, T):
            if np.isnan(col[t]):
                col[t] = col[t - 1]

        result[:, f] = col

    return result


def clip_outliers(matrix: np.ndarray, z_threshold: float = 5.0) -> np.ndarray:
    result = matrix.copy()
    for f in range(result.shape[1]):
        col = result[:, f]
        mu = np.nanmean(col)
        sig = np.nanstd(col)
        if sig > 1e-8:
            result[:, f] = np.clip(col, mu - z_threshold * sig, mu + z_threshold * sig)
    return result


class OnlineNormalizer:
    N_FEATURES = 12

    def __init__(self):
        self._count = np.zeros(self.N_FEATURES, dtype=np.float64)
        self._mean = np.zeros(self.N_FEATURES, dtype=np.float64)
        self._M = np.zeros(self.N_FEATURES, dtype=np.float64)

    def update(self, row: np.ndarray) -> None:
        for f in range(self.N_FEATURES):
            if np.isnan(row[f]):
                continue
            self._count[f] += 1
            delta = row[f] - self._mean[f]
            self._mean[f] += delta / self._count[f]
            delta2 = row[f] - self._mean[f]
            self._M[f] += delta * delta2

    @property
    def std(self) -> np.ndarray:
        variance = np.where(self._count > 1, self._M / (self._count - 1), 1.0)
        return np.sqrt(np.maximum(variance, 1e-8))

    def transform(self, matrix: np.ndarray) -> np.ndarray:
        return (matrix - self._mean) / self.std


def windows_to_tensor(windows: np.ndarray) -> torch.Tensor:
    transposed = windows.transpose(0, 2, 1).astype(np.float32)
    return torch.from_numpy(transposed)


class MarketDataPipeline:
    """Stateful pipeline for a single market. One instance per active
    market (RegimeGatedTCNStrategy keys these by Polymarket market_id)."""

    HISTORY_LIMIT = 512
    WINDOW_SIZE = 64

    def __init__(self, market_id: str):
        self.market_id = market_id
        self._buf = FeatureBuffer()
        self._normalizer = OnlineNormalizer()
        self._raw_rows: list[np.ndarray] = []

    def ingest(self, snap: OrderBookSnapshot) -> None:
        self._buf.update(snap)

        if not self._buf.is_ready():
            return

        row = compute_feature_row(snap, self._buf)
        arr = row.to_array()

        self._normalizer.update(arr)
        self._raw_rows.append(arr)

        if len(self._raw_rows) > self.HISTORY_LIMIT:
            self._raw_rows.pop(0)

    def get_tensor(self) -> Optional[torch.Tensor]:
        if len(self._raw_rows) < self.WINDOW_SIZE:
            return None

        matrix = np.stack(self._raw_rows[-self.WINDOW_SIZE :], axis=0)

        matrix = forward_fill(matrix)
        matrix = clip_outliers(matrix, z_threshold=5.0)
        matrix = self._normalizer.transform(matrix)
        matrix = np.clip(matrix, -5.0, 5.0)

        tensor = windows_to_tensor(matrix[np.newaxis, :, :])
        return tensor

    @property
    def tick_count(self) -> int:
        return len(self._raw_rows)

    @property
    def is_ready(self) -> bool:
        return len(self._raw_rows) >= self.WINDOW_SIZE


def market_event_to_snapshot(event: MarketEvent) -> Optional[OrderBookSnapshot]:
    """Converts a PREDICTION_MARKET_SNAPSHOT `MarketEvent` into an
    `OrderBookSnapshot`. Factored out of `RegimeGatedTCNStrategy` (the
    original, single caller) once `signal_service/main.py`'s regime-
    classifier consumer needed the identical conversion — both now call
    this instead of each keeping their own copy."""
    p = event.payload
    best_bid = p.get("best_bid")
    best_ask = p.get("best_ask")
    if best_bid is None or best_ask is None:
        return None
    return OrderBookSnapshot(
        timestamp=event.observed_at.timestamp(),
        best_bid=best_bid,
        best_ask=best_ask,
        bid_depth=p.get("bid_depth") or 0.0,
        ask_depth=p.get("ask_depth") or 0.0,
        volume_1h=(p.get("volume_24h") or 0.0) / 24.0,
        # trade_count / last_trade_size: structurally zero — see this
        # module's docstring for the upstream ingestion gap.
        trade_count=0.0,
        last_trade_price=p.get("yes_price", (best_bid + best_ask) / 2.0),
        last_trade_size=0.0,
        expiry_ts=p.get("expiry_ts") or 0.0,
    )
