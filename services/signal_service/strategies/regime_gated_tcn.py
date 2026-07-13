"""RegimeGatedTCNStrategy — TCN probability forecast on Polymarket order-book
features, gated by the fresh K-Means regime classifier (regime_classifier.py).

**What's real and ported as-is:** the TCN architecture and feature pipeline
(common/tcn_model.py, common/tcn_pipeline.py, ported from
projectChronos/models/tcn_model.py and data_pipeline.py) plus the actual
trained checkpoint (strategies/data/tcn_weights.pt) — confirmed genuine via
its own metadata (`best_val_brier=0.11316...` at `best_epoch=5`, matching
the README's claim exactly; see common/tcn_model.py's docstring). The
MIN_EDGE=0.04 threshold and the edge/expected-value gate below are ported
verbatim from projectChronos/scripts/validate_risk.py.

**What's NOT ported, and why:** the original's `p_ensemble` blended five
paid-LLM providers (Claude/GPT/Gemini/Grok/DeepSeek via litellm) with the
TCN's own `p_tcn` — a second, deeper LLM dependency in this repo beyond
Arbiter's (see apex-verify-repo-claims-before-porting memory). That
conflicts with "no paid LLM calls anywhere in this build," so every place
the original used `p_ensemble`, this strategy uses `p_tcn` (the model's own
`p_hat`) alone. The mandate never specified an LLM ensemble for this
strategy in the first place, so this isn't a downgrade of anything the
mandate actually asked for.

**Regime gating — a Phase 2 default policy, not a validated rule.** No
source repo ever paired a regime gate with this specific model (the
K-Means classifier didn't exist anywhere — see
apex-kmeans-regime-classifier-does-not-exist memory), so there's no
"ported" gating behavior to preserve. The policy here (block new signals
while the classifier reports "volatile"; allow "quiet"/"transitional";
don't block on an unknown/not-yet-available regime, since there's no basis
to treat unknown as unsafe) mirrors StatArb's own "don't trade in
breakdown regime" structural filter for consistency, but is explicitly a
default pending real scoring — like every strategy, its actual
LIVE/SHADOW/BENCHED status is Validation's call (Phase 3), not this
module's.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import torch

from common.contracts import MarketEvent, MarketEventType
from common.signal_contracts import (
    Direction,
    Instrument,
    Signal,
    SignalLeg,
    StatisticalBasis,
    StatisticalBasisType,
    deterministic_signal_id,
)
from common.tcn_model import TCNProbabilityModel
from common.tcn_pipeline import MarketDataPipeline, market_event_to_snapshot

from ..strategy import Strategy

DEFAULT_CHECKPOINT_PATH = Path(__file__).parent / "data" / "tcn_weights.pt"

# projectChronos/scripts/validate_risk.py: "minimum edge (p_model - p_market)
# to approve a trade" — ported as-is, not re-derived.
MIN_EDGE = 0.04

BLOCKED_REGIMES = frozenset({"volatile"})


def _load_model(checkpoint_path: Path) -> TCNProbabilityModel:
    ckpt = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
    model = TCNProbabilityModel(n_features=ckpt["n_features"])
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()
    return model


class RegimeGatedTCNStrategy(Strategy):
    strategy_id = "regime_gated_tcn"
    strategy_version = "1.0.0"

    def __init__(
        self,
        checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
        regime_reader: Callable[[], str | None] | None = None,
        regime_redis_url: str | None = None,
        min_edge: float = MIN_EDGE,
    ):
        """`regime_reader` is for tests (inject any callable directly —
        no Redis involved). `regime_redis_url` is for real use, where this
        strategy runs inside a worker process: pass the URL, not a
        pre-built reader, and this builds its own sync Redis connection
        after unpickling — see regime_reader.py's docstring for why that
        distinction matters. If neither is given, the regime gate is
        always a no-op (`None`, never blocks) rather than raising, so
        constructing this strategy without wiring regime lookups doesn't
        fail — it just can't be gated by regime yet."""
        self._model = _load_model(checkpoint_path)
        if regime_reader is not None:
            self._regime_reader = regime_reader
        elif regime_redis_url is not None:
            from ..regime_reader import make_sync_regime_reader

            self._regime_reader = make_sync_regime_reader(regime_redis_url)
        else:
            self._regime_reader = lambda: None
        self._min_edge = min_edge
        self._pipelines: dict[str, MarketDataPipeline] = {}

    def on_market_event(self, event: MarketEvent) -> Signal | None:
        if event.event_type != MarketEventType.PREDICTION_MARKET_SNAPSHOT:
            return None

        market_id = event.symbol
        snap = market_event_to_snapshot(event)
        if snap is None:
            return None

        pipeline = self._pipelines.setdefault(market_id, MarketDataPipeline(market_id))
        pipeline.ingest(snap)
        if not pipeline.is_ready:
            return None

        regime = self._regime_reader()
        if regime in BLOCKED_REGIMES:
            return None

        return self._evaluate(market_id, event, pipeline, regime)

    def _evaluate(
        self, market_id: str, event: MarketEvent, pipeline: MarketDataPipeline, regime: str | None
    ) -> Signal | None:
        tensor = pipeline.get_tensor()
        if tensor is None:
            return None

        with torch.no_grad():
            p_hat, _logit, sigma = self._model(tensor)
        p_tcn = float(p_hat.item())
        sigma_val = float(sigma.item())

        p_market = event.payload.get("yes_price")
        if p_market is None or p_market <= 0.0 or p_market >= 1.0:
            return None

        edge = p_tcn - p_market
        # projectChronos/scripts/validate_risk.py's EV formula, ported
        # verbatim: b = decimal odds - 1, ev = p*b - (1-p).
        b = (1.0 / p_market) - 1.0
        ev = p_tcn * b - (1.0 - p_tcn)

        if edge > self._min_edge and ev > 0:
            direction = Direction.LONG  # buy YES — model thinks it's underpriced
        elif -edge > self._min_edge and ev < 0:
            direction = Direction.SHORT  # buy NO — model thinks YES is overpriced
        else:
            return None

        instrument = Instrument(symbol=market_id, asset_class="prediction_market", venue="polymarket")
        confidence = max(0.0, min(1.0, abs(edge) / (2 * self._min_edge)))

        expiry_ts = event.payload.get("expiry_ts") or 0.0
        remaining_s = max(0.0, expiry_ts - event.observed_at.timestamp())
        horizon = timedelta(seconds=min(remaining_s, timedelta(days=7).total_seconds())) if remaining_s > 0 else timedelta(days=1)

        discriminator = f"{market_id}:{event.event_id}"
        return Signal(
            signal_id=deterministic_signal_id(self.strategy_id, discriminator),
            idempotency_key=discriminator,
            source_event_id=event.event_id,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            generated_at=datetime.now(timezone.utc),
            legs=[SignalLeg(instrument=instrument, direction=direction)],
            confidence=confidence,
            statistical_basis=StatisticalBasis(
                type=StatisticalBasisType.MODEL_PROBABILITY,
                value=p_tcn,
                supporting_metrics={
                    "p_market": p_market,
                    "edge": edge,
                    "sigma": sigma_val,
                    "ev": ev,
                    "min_edge": self._min_edge,
                },
            ),
            horizon=horizon,
            regime_context=regime,
        )
