"""RiskGate — ARCHITECTURE.md §1.4's core pipeline:

1. Consumes Signal events (conceptually — this module is the evaluation
   function itself; bus-consumption wiring is main.py-level plumbing not
   built yet, consistent with every other phase this session).
2. Checks the emitting strategy's current StrategyStatus — not trusting a
   flag on the signal itself, via an injected status lookup.
3. If SHADOW/BENCHED/CANDIDATE/VALIDATING: rejects, does not size.
4. If LIVE: runs it through position sizing + portfolio-level constraint
   checks and returns an approved sizing decision, or a rejection reason.
   Never places an order itself — see execution.py for why that's a
   distinct step within the same service (§1.4's "keeping them as one
   service with an internal function boundary" reasoning), not a
   trust-the-caller handoff.

**The novel unification this module does that neither source repo does on
its own**: StatisticalArbitrageEngine and projectChronos are each single-
asset-class systems, each with their own Kelly sizer and their own
drawdown monitor. A Signal here can be equity (StatArb) or
prediction_market (CrossMarket, RegimeGatedTCN) — this module routes to
the right sizer by `Instrument.asset_class` (common/kelly_sizing.py's two
ported implementations), but applies ONE shared portfolio-level drawdown
monitor and ONE shared correlated-group tracker across both asset classes,
because a drawdown or a correlated-ticker breach doesn't care which one
caused it.

**Required external inputs this module deliberately does NOT source
itself** (the not-yet-built main.py wiring layer's job, same scoping
pattern as every prior phase):
- `equity_stats` for equity signals — trailing win_rate/avg_win/avg_loss
  per pair. Phase 3's decay monitor tracks rolling returns/Brier, not this
  exact win/loss-trade shape; bridging that is real wiring work, not
  invented here.
- `price_y` for equity signals — Risk & Execution is the layer that reads
  "latest price per instrument" from Redis per §3; this module just needs
  the number handed to it, not the Redis client.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from common.kelly_sizing import (
    BOOTSTRAP_NOTIONAL_PCT,
    BinarySizingDecision,
    DrawdownMonitor,
    EquitySizingDecision,
    binary_kelly_size,
    round_short_leg,
    size_equity_bootstrap,
    size_equity_position,
)
from common.signal_contracts import Direction, Signal
from common.validation_contracts import StrategyStatus
from risk_execution.correlated_groups import CorrelatedGroupTracker, is_blacklisted

logger = logging.getLogger(__name__)

PORTFOLIO_MAX_EXPOSURE_PCT = 0.80  # never hold more than 80% of equity in open positions at once
SIZEABLE_STATUS = {StrategyStatus.LIVE}


@dataclass
class EquityTrailingStats:
    win_rate: float
    avg_win: float
    avg_loss: float


@dataclass
class RiskDecision:
    approved: bool
    reason: str = ""
    sizing: EquitySizingDecision | BinarySizingDecision | None = None
    risk_checks_passed: list[str] = field(default_factory=list)


class RiskGate:
    def __init__(
        self,
        equity: float,
        risk_per_trade: float = 0.015,
        kelly_fraction: float = 0.5,
        dd_soft_limit: float = 0.06,
        dd_hard_limit: float = 0.12,
        portfolio_max_exposure_pct: float = PORTFOLIO_MAX_EXPOSURE_PCT,
        correlated_tracker: CorrelatedGroupTracker | None = None,
        bootstrap_notional_pct: float = BOOTSTRAP_NOTIONAL_PCT,
    ):
        self.bootstrap_notional_pct = bootstrap_notional_pct
        self.equity = equity
        self.risk_per_trade = risk_per_trade
        self.kelly_fraction = kelly_fraction
        self.dd_monitor = DrawdownMonitor(soft_limit=dd_soft_limit, hard_limit=dd_hard_limit)
        self.dd_monitor.update(equity)  # the first peak is the starting capital
        self.portfolio_max_exposure_pct = portfolio_max_exposure_pct
        self.correlated_tracker = correlated_tracker or CorrelatedGroupTracker()
        self._current_exposure = 0.0
        self._open_notional: dict[str, float] = {}

    def evaluate_signal(
        self,
        signal: Signal,
        strategy_status: StrategyStatus | None,
        *,
        equity_stats: EquityTrailingStats | None = None,
        price_y: float | None = None,
        price_x: float | None = None,
    ) -> RiskDecision:
        if strategy_status is None:
            return RiskDecision(approved=False, reason=f"strategy {signal.strategy_id!r} is not registered with Validation")

        if strategy_status not in SIZEABLE_STATUS:
            # §1.4: "If SHADOW or BENCHED: logs the signal, does not size
            # it" — generalized to every non-LIVE status (CANDIDATE and
            # VALIDATING haven't earned sizing either).
            return RiskDecision(approved=False, reason=f"strategy status is {strategy_status.value} — signal logged, not sized")

        tickers = [leg.instrument.symbol for leg in signal.legs]
        pair_name = "/".join(tickers) if len(tickers) == 2 else tickers[0]

        if is_blacklisted(pair_name):
            return RiskDecision(approved=False, reason=f"{pair_name} is permanently blacklisted")

        dd_scale = self.dd_monitor.update(self.equity)
        if dd_scale == 0.0:
            return RiskDecision(approved=False, reason=f"drawdown circuit breaker halted ({self.dd_monitor.summary})")

        correlated_reason = self.correlated_tracker.would_breach(tickers)
        if correlated_reason:
            return RiskDecision(approved=False, reason=correlated_reason)

        asset_class = signal.legs[0].instrument.asset_class
        if asset_class == "equity":
            sizing = self._size_equity(signal, dd_scale, equity_stats, price_y, price_x)
            if len(signal.legs) == 2:
                sizing = round_short_leg(sizing, y_is_short=signal.legs[0].direction == Direction.SHORT)
        else:
            sizing = self._size_binary(signal)

        if not sizing.approved:
            return RiskDecision(approved=False, reason=sizing.rejection_reason, sizing=sizing)

        # Portfolio exposure is checked against existing exposure PLUS this
        # signal's own sized notional — checking only existing exposure
        # would let a position that itself pushes the portfolio over the
        # cap slip through right up until the position after it. Caught in
        # testing: a case with 79% utilized and an 80% cap approved a new
        # position it should have blocked, because the check ran before
        # sizing and had no way to know how much this position would add.
        new_notional = sizing.gross_notional if isinstance(sizing, EquitySizingDecision) else sizing.position_size_usd
        exposure_reason = self._check_portfolio_exposure(new_notional)
        if exposure_reason:
            return RiskDecision(approved=False, reason=exposure_reason, sizing=sizing)

        return RiskDecision(
            approved=True,
            sizing=sizing,
            risk_checks_passed=[
                "strategy_status_live",
                "not_blacklisted",
                "drawdown_circuit_breaker",
                "correlated_group_cap",
                "portfolio_max_exposure",
            ],
        )

    def _size_equity(
        self,
        signal: Signal,
        dd_scale: float,
        equity_stats: EquityTrailingStats | None,
        price_y: float | None,
        price_x: float | None,
    ) -> EquitySizingDecision:
        if price_y is None or price_y <= 0:
            return EquitySizingDecision(approved=False, rejection_reason="no current price supplied for equity sizing")
        if price_x is None or price_x <= 0:
            return EquitySizingDecision(approved=False, rejection_reason="no current price supplied for the hedge (X) leg")

        hedge_ratio = next((leg.weight for leg in signal.legs if leg.weight is not None), 1.0)

        # No Kelly inputs yet: either the pair has too few closed trades
        # (equity_stats is None), or it has never lost (avg_loss == 0, so
        # the Kelly payoff ratio is undefined). Both get the fixed
        # bootstrap size — see size_equity_bootstrap. A pair with enough
        # history and no wins still goes through Kelly and is rejected.
        if equity_stats is None or (equity_stats.avg_loss == 0 and equity_stats.avg_win > 0):
            return size_equity_bootstrap(
                equity=self.equity,
                hedge_ratio=hedge_ratio,
                price_y=price_y,
                price_x=price_x,
                dd_scale=dd_scale,
                bootstrap_notional_pct=self.bootstrap_notional_pct,
            )

        return size_equity_position(
            equity=self.equity,
            win_rate=equity_stats.win_rate,
            avg_win=equity_stats.avg_win,
            avg_loss=equity_stats.avg_loss,
            hedge_ratio=hedge_ratio,
            price_y=price_y,
            price_x=price_x,
            risk_per_trade=self.risk_per_trade,
            dd_scale=dd_scale,
            kelly_fraction=self.kelly_fraction,
        )

    def _size_binary(self, signal: Signal) -> BinarySizingDecision:
        p_model = signal.statistical_basis.value
        p_market = signal.statistical_basis.supporting_metrics.get("p_market") or signal.statistical_basis.supporting_metrics.get(
            "polymarket_probability"
        )
        if p_market is None:
            return BinarySizingDecision(approved=False, rejection_reason="signal carries no p_market in supporting_metrics")

        # Both numbers are quoted for the YES outcome. A SHORT leg means
        # "buy NO", so the bet being sized is the NO contract: its model
        # probability and its price are the complements. Without this a
        # buy-NO signal (p_model < p_market by construction) always came
        # out as negative Kelly and was rejected.
        if signal.legs[0].direction == Direction.SHORT:
            p_model, p_market = 1.0 - p_model, 1.0 - p_market

        return binary_kelly_size(p_model=p_model, p_market=p_market, bankroll=self.equity, kelly_fraction=self.kelly_fraction)

    def _check_portfolio_exposure(self, new_notional: float) -> str | None:
        cap = self.equity * self.portfolio_max_exposure_pct
        projected = self._current_exposure + new_notional
        if projected > cap:
            return f"portfolio max exposure breached: ${projected:.2f} (existing ${self._current_exposure:.2f} + new ${new_notional:.2f}) > ${cap:.2f}"
        return None

    def record_position_opened(self, tickers: list[str], notional: float, position_id: str | None = None) -> None:
        """`notional` is gross (both legs). Pass `position_id` so that the
        close releases exactly this amount: the caller at close time only
        knows fill prices, and the difference would otherwise accumulate."""
        if position_id is not None:
            self._open_notional[position_id] = notional
        self.correlated_tracker.record_open(tickers)
        self._current_exposure += notional

    def record_position_closed(self, tickers: list[str], notional: float, position_id: str | None = None) -> None:
        if position_id is not None:
            notional = self._open_notional.pop(position_id, notional)
        self.correlated_tracker.record_close(tickers)
        self._current_exposure = max(0.0, self._current_exposure - notional)

    def record_realized_pnl(self, pnl: float) -> None:
        """Moves equity, and so sizing and the drawdown, by the result of a
        closed position. Open positions don't count until they close."""
        self.equity += pnl
        self.dd_monitor.update(self.equity)

    @property
    def current_exposure(self) -> float:
        """Read-only view of tracked open notional — for main.py's
        RiskLimit-to-Postgres sync (the dashboard's utilization display),
        which has no other reason to reach into a private attribute."""
        return self._current_exposure
