import time

import numpy as np
import torch

from common.tcn_model import TCNProbabilityModel
from common.tcn_pipeline import MarketDataPipeline, OrderBookSnapshot


def _make_snapshot(now: float, i: int, rng: np.random.Generator, prob: float, expiry: float) -> OrderBookSnapshot:
    spread = rng.uniform(0.005, 0.025)
    return OrderBookSnapshot(
        timestamp=now + i * 60,
        best_bid=prob - spread / 2,
        best_ask=prob + spread / 2,
        bid_depth=rng.uniform(50, 500),
        ask_depth=rng.uniform(50, 500),
        volume_1h=rng.uniform(100, 2000),
        trade_count=rng.integers(1, 30),
        last_trade_price=prob + rng.normal(0, 0.005),
        last_trade_size=rng.uniform(1, 50),
        expiry_ts=expiry,
    )


def test_pipeline_produces_valid_tensor_after_64_ticks():
    pipe = MarketDataPipeline("TEST-MARKET")
    now = time.time()
    expiry = now + 15 * 86400
    rng = np.random.default_rng(42)
    prob = 0.55

    for i in range(80):
        prob += rng.normal(0, 0.01)
        prob = np.clip(prob, 0.01, 0.99)
        pipe.ingest(_make_snapshot(now, i, rng, prob, expiry))

    assert pipe.is_ready
    tensor = pipe.get_tensor()
    assert tensor is not None
    assert tensor.shape == (1, 12, 64)
    assert not torch.isnan(tensor).any()
    assert not torch.isinf(tensor).any()
    assert tensor.abs().max().item() <= 5.0


def test_pipeline_not_ready_before_64_ticks():
    pipe = MarketDataPipeline("TEST-MARKET")
    now = time.time()
    rng = np.random.default_rng(1)
    for i in range(20):
        pipe.ingest(_make_snapshot(now, i, rng, 0.5, now + 86400))
    assert not pipe.is_ready
    assert pipe.get_tensor() is None


def test_real_checkpoint_loads_and_infers_on_pipeline_output():
    ckpt_path = "signal_service/strategies/data/tcn_weights.pt"
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=True)
    model = TCNProbabilityModel(n_features=ckpt["n_features"])
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    pipe = MarketDataPipeline("TEST-MARKET")
    now = time.time()
    expiry = now + 15 * 86400
    rng = np.random.default_rng(7)
    prob = 0.5
    for i in range(80):
        prob += rng.normal(0, 0.01)
        prob = np.clip(prob, 0.01, 0.99)
        pipe.ingest(_make_snapshot(now, i, rng, prob, expiry))

    tensor = pipe.get_tensor()
    with torch.no_grad():
        p_hat, logit, sigma = model(tensor)

    assert p_hat.shape == (1, 1)
    assert 0.0 <= p_hat.item() <= 1.0
    assert sigma.item() > 0
