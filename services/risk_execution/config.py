"""Risk & Execution settings — including the live-execution flags the
mandate calls a hard requirement: "an explicit, default-false, clearly-
commented config flag gating live execution (with a comment explaining
operational/legal prerequisites before ever flipping it, specifically for
prediction markets)."

**Design choice: the flag decides which endpoint gets used, not an
independently-set URL.** An earlier draft had a separate
`alpaca_trading_base_url` setting alongside the flag — two independent
knobs that could disagree (URL pointed at live, flag left at its default
False, or vice versa). Collapsed into one: `resolve_alpaca_base_url()`
returns Alpaca's paper endpoint unless `enable_live_equities_execution` is
explicitly True. There is exactly one thing to get wrong, not two things
that could contradict each other.
"""

from __future__ import annotations

from common.config import BaseIngestionSettings

ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"
ALPACA_LIVE_BASE_URL = "https://api.alpaca.markets"


class RiskExecutionSettings(BaseIngestionSettings):
    # Docker-network default (matches dashboard-backend's compose
    # environment) — override via env var for a non-Docker run.
    database_url: str = "postgresql+asyncpg://apex:apex_dev@db:5432/apex"

    # ── sizing / circuit breaker ──────────────────────────────────────
    capital: float = 100_000.0
    risk_per_trade: float = 0.015  # StatisticalArbitrageEngine/config.py RiskConfig default
    kelly_fraction: float = 0.5  # half-Kelly, both asset classes
    max_drawdown: float = 0.12  # hard limit; soft limit is max_drawdown * 0.5 (backtester.py's real wiring)
    portfolio_max_exposure_pct: float = 0.80
    # Y-leg notional, as a fraction of capital, for a pair with no usable
    # Kelly history yet (see common/kelly_sizing.size_equity_bootstrap).
    # A policy default, not a validated number.
    bootstrap_notional_pct: float = 0.01

    # ── Alpaca (equities) ──────────────────────────────────────────────
    alpaca_api_key: str = ""
    alpaca_api_secret: str = ""
    alpaca_rate_limit_per_minute: int = 180
    fills_poll_interval_s: float = 30.0  # Phase 7 — see fills_poller.py for why polling, not Alpaca's WebSocket stream

    # ══════════════════════════════════════════════════════════════════
    # LIVE EXECUTION FLAGS — read this whole block before ever setting
    # either of these to True. Both default False. Flipping either one
    # means this system starts risking real money, not paper.
    # ══════════════════════════════════════════════════════════════════
    #
    # ENABLE_LIVE_EQUITIES_EXECUTION
    #   Prerequisites before setting True:
    #     - A live (non-paper) Alpaca brokerage account, funded, with all
    #       required risk disclosures acknowledged through Alpaca directly.
    #     - You have reviewed every RiskLimit threshold in this service
    #       (max_drawdown, portfolio_max_exposure_pct, kelly_fraction,
    #       correlated-group caps) and are comfortable losing real money at
    #       those thresholds — they were tuned against paper/backtest
    #       behavior, not validated against live slippage or partial fills.
    #     - You understand this flag alone controls which Alpaca endpoint
    #       is used (see resolve_alpaca_base_url below) — there is no
    #       separate URL setting to also get right.
    #
    # ENABLE_LIVE_POLYMARKET_EXECUTION
    #   Prerequisites before setting True — read ALL of these, this is not
    #   a formality:
    #     - Prediction-market trading with real funds is a materially
    #       different legal and regulatory situation than equities trading
    #       through a registered broker. Whether you are permitted to do
    #       this at all depends on your jurisdiction, your residency
    #       status, and Polymarket's own access rules at the time you read
    #       this (which have changed materially over time, including
    #       CFTC enforcement history in the US) — none of that is fixed or
    #       known by this code, and this comment is not legal advice.
    #     - You are responsible for independently confirming, with your
    #       own legal/compliance judgment (a lawyer, not an LLM), that you
    #       are permitted to trade real funds on Polymarket from your
    #       jurisdiction before this flag is ever set True.
    #     - Real execution requires on-chain wallet infrastructure (private
    #       key custody, USDC funding, gas, CLOB order signing) that this
    #       codebase does NOT implement as of this phase — see
    #       execution.py's PolymarketExecutionClient, which deliberately
    #       raises rather than fabricates a working live trading path.
    #       Setting this flag True today does not make Polymarket orders
    #       start executing; it exists so the gate is already wired in
    #       when that client eventually gets built, per the mandate's
    #       explicit requirement to preserve this as a hard requirement
    #       for later phases.
    enable_live_equities_execution: bool = False
    enable_live_polymarket_execution: bool = False


def resolve_alpaca_base_url(settings: RiskExecutionSettings) -> str:
    return ALPACA_LIVE_BASE_URL if settings.enable_live_equities_execution else ALPACA_PAPER_BASE_URL
