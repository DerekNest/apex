"""TCN probability model — ported verbatim from projectChronos/models/tcn_model.py.

Architecture only. The real trained checkpoint
(signal_service/strategies/data/tcn_weights.pt, copied from
projectChronos/models/tcn_weights.pt) is loaded separately by
RegimeGatedTCNStrategy — confirmed via the checkpoint's own metadata dict
to be genuine, not just a README claim: `best_val_brier=0.11316...` at
`best_epoch=5` matches "val_brier = 0.113 at epoch 5" exactly, and
`train_args['focal_alpha']=0.8` matches the documented focal loss alpha.
See apex-verify-repo-claims-before-porting memory for the broader pattern
this confirmation is part of — this is the one component in that pattern
that checked out completely.

No LLM ensemble anywhere in this file or the checkpoint — the multi-
provider paid-LLM blending layer found in projectChronos's `predict/
SKILL.md` lived entirely outside the model/checkpoint, in a separate
orchestration layer that isn't ported (mandate: no paid LLM calls anywhere
in this build). RegimeGatedTCNStrategy uses `p_hat` from this model alone.
"""

from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F


class CausalConv1d(nn.Module):
    """Causal dilated 1d convolution with left-only padding — output at
    timestep t depends only on inputs at t' <= t, matching the live
    inference constraint of never having future data."""

    def __init__(self, in_channels: int, out_channels: int, kernel_size: int, dilation: int):
        super().__init__()
        self.padding = (kernel_size - 1) * dilation
        self.conv = nn.Conv1d(
            in_channels,
            out_channels,
            kernel_size=kernel_size,
            dilation=dilation,
            padding=0,
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = F.pad(x, (self.padding, 0))
        return self.conv(x)


class TCNResidualBlock(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, kernel_size: int, dilation: int):
        super().__init__()

        self.conv1 = CausalConv1d(in_channels, out_channels, kernel_size, dilation)
        self.bn1 = nn.BatchNorm1d(out_channels)

        self.conv2 = CausalConv1d(out_channels, out_channels, kernel_size, dilation)
        self.bn2 = nn.BatchNorm1d(out_channels)

        self.residual_proj = (
            nn.Conv1d(in_channels, out_channels, kernel_size=1) if in_channels != out_channels else nn.Identity()
        )

        self.dropout = nn.Dropout(p=0.1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        residual = self.residual_proj(x)

        out = F.gelu(self.bn1(self.conv1(x)))
        out = self.dropout(out)
        out = F.gelu(self.bn2(self.conv2(out)))
        out = self.dropout(out)

        return F.gelu(out + residual)


class TCNProbabilityModel(nn.Module):
    """Two blocks of four dilated residual layers, global average pool,
    two output heads (probability logit + uncertainty sigma). Input:
    (batch, 12, 64) float32. See tcn_model.py's original docstring
    (preserved in git history of the source repo) for the receptive-field
    derivation — 61 ticks, just covers the 64-tick window."""

    def __init__(self, n_features: int = 12, n_channels: int = 64, kernel_size: int = 3):
        super().__init__()

        self.block1 = nn.Sequential(
            TCNResidualBlock(n_features, 32, kernel_size, dilation=1),
            TCNResidualBlock(32, n_channels, kernel_size, dilation=2),
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=4),
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=8),
        )

        self.block2 = nn.Sequential(
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=1),
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=2),
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=4),
            TCNResidualBlock(n_channels, n_channels, kernel_size, dilation=8),
        )

        self.global_avg_pool = nn.AdaptiveAvgPool1d(1)

        self.prob_head = nn.Linear(n_channels, 1)

        self.sigma_head = nn.Sequential(
            nn.Linear(n_channels, 1),
            nn.Softplus(),
        )

        self._init_weights()

    def _init_weights(self) -> None:
        for m in self.modules():
            if isinstance(m, nn.Conv1d):
                nn.init.kaiming_uniform_(m.weight, nonlinearity="relu")
                if m.bias is not None:
                    nn.init.zeros_(m.bias)
            elif isinstance(m, nn.Linear):
                nn.init.xavier_uniform_(m.weight)
                nn.init.zeros_(m.bias)

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        out = self.block1(x)
        out = self.block2(out)

        out = self.global_avg_pool(out).squeeze(-1)

        logit = self.prob_head(out)
        p_hat = torch.sigmoid(logit)
        sigma = self.sigma_head(out)

        return p_hat, logit, sigma
