"""Position-sizing math — two real, independently-developed Kelly
implementations, ported rather than re-derived, plus the drawdown circuit
breaker that gates both.

**Equity/StatArb side** — ported from
StatisticalArbitrageEngine/risk_manager.py: `spread_kelly_size` (fractional
Kelly adapted to spread P&L, half-Kelly by default) and
`volatility_target_size` (size so each pair contributes equal daily vol to
the portfolio). `size_equity_position` reproduces the exact combined
formula from backtester.py's `_compute_position_size` — the formula that
used in that repo's walk-forward backtest, not a re-derivation of
"something like it" (that repo has since withdrawn its headline Sharpe):

    notional_y = equity * kelly_f * dd_scale * risk_per_trade / 0.02
    notional_y = min(notional_y, equity * 0.25)   # hard cap
    reject if notional_y < $500                    # dust floor

**Prediction-market side** — ported from
projectChronos/scripts/validate_risk.py's `_compute_kelly`: binary-market
Kelly (`f* = (b*p - q) / b`, b = decimal_odds - 1), half-Kelly, dual
pct/USD caps, dust floor. That source file ships its own hand-verified
self-test with exact expected dollar amounts (test 1: $500 pct-cap on a
$10k bankroll; test 8: $50 on a $1k bankroll; test 9: $27.30ish on thin
edge) — common/tests/test_kelly_sizing.py reproduces those same numbers
against this port, not just generic sanity checks, so a porting mistake
that still "looks reasonable" would still get caught.

`DrawdownMonitor` — ported verbatim from risk_manager.py: soft/hard
drawdown circuit breaker with linear de-risking between the two and
hysteresis on recovery (only resumes once drawdown drops below half the
soft limit, not the instant it dips under the soft limit — avoids
flapping in and out of the halted state at the boundary).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace


# ---------------------------------------------------------------------------
# Equity / spread-trade Kelly (StatisticalArbitrageEngine/risk_manager.py)
# ---------------------------------------------------------------------------


def spread_kelly_size(
    win_rate: float,
    avg_win: float,
    avg_loss: float,
    kelly_fraction: float = 0.5,
) -> float:
    """Fractional Kelly for spread trades: f* = (b*p - q) / b, where
    b = |avg_win / avg_loss|, p = win_rate, q = 1 - win_rate. Capped at
    0.25 (never bet more than 25% of capital on one pair) — ported
    verbatim, including the hard cap."""
    if avg_loss >= 0 or avg_win <= 0 or win_rate <= 0:
        return 0.0

    q = 1.0 - win_rate
    b = abs(avg_win / avg_loss)
    f_full = (b * win_rate - q) / b
    f_kelly = max(0.0, f_full * kelly_fraction)

    return min(f_kelly, 0.25)


def volatility_target_size(
    capital: float,
    spread_daily_vol: float,
    portfolio_vol_target: float = 0.10,
    n_pairs: int = 5,
    price_y: float = 100.0,
) -> int:
    """Size a pair position so its daily vol contribution equals
    portfolio_vol_target / sqrt(n_pairs). Returns share count for the Y
    leg. Ported verbatim."""
    per_pair_vol_target = (portfolio_vol_target / (n_pairs**0.5)) / (252**0.5)
    dollar_target = (per_pair_vol_target * capital) / spread_daily_vol
    return max(1, int(dollar_target / price_y))


def compute_trade_cost(
    notional_y: float,
    notional_x: float,
    commission_pct: float = 0.001,
    slippage_pct: float = 0.0005,
) -> float:
    """Round-trip cost estimate for one pair trade (2 legs x entry+exit =
    4 fills). Ported verbatim."""
    total_notional = notional_y + notional_x
    cost_per_fill = (commission_pct + slippage_pct) * total_notional
    return cost_per_fill * 4


@dataclass
class EquitySizingDecision:
    approved: bool
    notional_y: float = 0.0
    shares_y: float = 0.0
    shares_x: float = 0.0
    kelly_fraction: float = 0.0
    rejection_reason: str = ""
    notional_x: float = 0.0

    @property
    def gross_notional(self) -> float:
        """Capital tied up by both legs, which is what an exposure cap has to
        count: a short leg is exposure too."""
        return self.notional_y + self.notional_x


MIN_NOTIONAL_USD = 500.0  # backtester.py's dust floor


def size_equity_position(
    equity: float,
    win_rate: float,
    avg_win: float,
    avg_loss: float,
    hedge_ratio: float,
    price_y: float,
    risk_per_trade: float,
    dd_scale: float,
    kelly_fraction: float = 0.5,
    price_x: float | None = None,
) -> EquitySizingDecision:
    """Reproduces backtester.py's `_compute_position_size` combined
    formula exactly for the Y-leg notional — see module docstring for the
    exact expression. The X leg is sized by `_hedged_share_counts`."""
    hedge_problem = _hedge_problem(hedge_ratio, price_x)
    if hedge_problem:
        return EquitySizingDecision(approved=False, rejection_reason=hedge_problem)
    f = spread_kelly_size(win_rate, avg_win, avg_loss, kelly_fraction)
    if f <= 0:
        return EquitySizingDecision(approved=False, kelly_fraction=f, rejection_reason="kelly fraction <= 0 — no positive edge")

    notional_y = equity * f * dd_scale * risk_per_trade / 0.02
    notional_y = min(notional_y, equity * 0.25)

    if notional_y < MIN_NOTIONAL_USD:
        return EquitySizingDecision(
            approved=False,
            kelly_fraction=f,
            rejection_reason=f"sized notional ${notional_y:.2f} below minimum ${MIN_NOTIONAL_USD:.2f} — dust order",
        )

    shares_y, shares_x = _hedged_share_counts(notional_y, hedge_ratio, price_y, price_x)
    return EquitySizingDecision(
        approved=True, notional_y=notional_y, notional_x=shares_x * price_x, shares_y=shares_y, shares_x=shares_x, kelly_fraction=f
    )


def _hedge_problem(hedge_ratio: float, price_x: float | None) -> str | None:
    if price_x is None or price_x <= 0:
        return "no current price supplied for the hedge (X) leg"
    if hedge_ratio <= 0:
        # The legs of a spread signal always point in opposite directions.
        # With a negative slope both legs would have to point the same way
        # to hold the spread, so there is no size that hedges this signal.
        return f"hedge ratio {hedge_ratio:.4f} is not positive, so the two legs would not offset each other"
    return None


def _hedged_share_counts(notional_y: float, hedge_ratio: float, price_y: float, price_x: float) -> tuple[float, float]:
    """Share counts for both legs of a spread. `hedge_ratio` is the slope
    of log(Y) on log(X) (common/spread_model.py), so it scales DOLLARS, not
    shares: the spread log(Y) - h*log(X) is held by $1 of Y against $h of
    X. An earlier version used `shares_x = shares_y * hedge_ratio`, which
    is only right when both prices are equal — on the first real GS/C
    trade (GS ~$1054, C ~$139) it put ~$39.8k of GS against ~$4.7k of C,
    i.e. an almost unhedged long."""
    shares_y = notional_y / price_y
    shares_x = hedge_ratio * notional_y / price_x
    return shares_y, shares_x


def round_short_leg(sizing: EquitySizingDecision, y_is_short: bool) -> EquitySizingDecision:
    """Round the short leg down to whole shares and shrink the long leg by
    the same proportion.

    Alpaca rejects fractional short sales, so the short leg has to be a
    whole number of shares. Rounding it alone would undo the dollar hedge,
    and at bootstrap size (about $1,000 a leg) by a lot: a short leg of one
    $1,054 share rounds to zero, which used to leave the long leg open with
    no hedge at all. A pair whose short leg rounds to zero is rejected."""
    if not sizing.approved:
        return sizing
    short_shares = sizing.shares_y if y_is_short else sizing.shares_x
    # The tolerance keeps 34.0 stored as 33.999999999 from losing a share.
    whole_shares = float(math.floor(short_shares + 1e-9))
    if whole_shares < 1:
        return replace(
            sizing,
            approved=False,
            rejection_reason=f"short leg is {short_shares:.2f} shares, which rounds to zero whole shares, so the pair cannot be hedged at this size",
        )
    scale = whole_shares / short_shares
    return replace(
        sizing,
        notional_y=sizing.notional_y * scale,
        notional_x=sizing.notional_x * scale,
        shares_y=whole_shares if y_is_short else sizing.shares_y * scale,
        shares_x=sizing.shares_x * scale if y_is_short else whole_shares,
    )


BOOTSTRAP_NOTIONAL_PCT = 0.01


def size_equity_bootstrap(
    equity: float,
    hedge_ratio: float,
    price_y: float,
    price_x: float | None,
    dd_scale: float,
    bootstrap_notional_pct: float = BOOTSTRAP_NOTIONAL_PCT,
) -> EquitySizingDecision:
    """Fixed small size for a pair that has no usable Kelly inputs yet.

    Kelly needs a pair's own realized win/loss history, and a pair only
    gets history by trading — sizing strictly from that history means no
    pair can ever place its first trade. Until the history exists, a
    LIVE strategy's pair trades at `bootstrap_notional_pct` of equity
    (default 1%, a policy default, not a validated number), still scaled
    by the drawdown breaker and still subject to the dust floor and every
    other RiskGate check. `kelly_fraction` is reported as 0.0 so a
    bootstrap-sized position is distinguishable from a Kelly-sized one."""
    hedge_problem = _hedge_problem(hedge_ratio, price_x)
    if hedge_problem:
        return EquitySizingDecision(approved=False, rejection_reason=hedge_problem)

    notional_y = equity * bootstrap_notional_pct * dd_scale
    if notional_y < MIN_NOTIONAL_USD:
        return EquitySizingDecision(
            approved=False,
            rejection_reason=f"bootstrap notional ${notional_y:.2f} below minimum ${MIN_NOTIONAL_USD:.2f} — dust order",
        )
    shares_y, shares_x = _hedged_share_counts(notional_y, hedge_ratio, price_y, price_x)
    return EquitySizingDecision(
        approved=True, notional_y=notional_y, notional_x=shares_x * price_x, shares_y=shares_y, shares_x=shares_x, kelly_fraction=0.0
    )


# ---------------------------------------------------------------------------
# Binary-market Kelly (projectChronos/scripts/validate_risk.py)
# ---------------------------------------------------------------------------

BINARY_KELLY_FRACTION = 0.5
BINARY_MAX_POSITION_PCT = 0.05
BINARY_MAX_POSITION_USD = 500.0
BINARY_MIN_POSITION_USD = 5.0


@dataclass
class BinarySizingDecision:
    approved: bool
    position_size_usd: float = 0.0
    kelly_fraction: float = 0.0
    rejection_reason: str = ""


def binary_kelly_size(
    p_model: float,
    p_market: float,
    bankroll: float,
    kelly_fraction: float = BINARY_KELLY_FRACTION,
    max_position_pct: float = BINARY_MAX_POSITION_PCT,
    max_position_usd: float = BINARY_MAX_POSITION_USD,
    min_position_usd: float = BINARY_MIN_POSITION_USD,
) -> BinarySizingDecision:
    """f* = (b*p - q) / b, b = decimal_odds - 1 = (1/p_market) - 1.
    Half-Kelly by default, dual pct/USD caps, dust floor. Ported from
    validate_risk.py's `_compute_kelly` — same degenerate-case handling
    (decimal_odds <= 1, f* <= 0, sized position below the dust floor)."""
    if p_market <= 0.0:
        return BinarySizingDecision(approved=False, rejection_reason="p_market <= 0 — cannot compute decimal odds")

    decimal_odds = 1.0 / p_market
    b = decimal_odds - 1.0
    p = p_model
    q = 1.0 - p

    if b <= 0:
        return BinarySizingDecision(approved=False, rejection_reason=f"decimal_odds {decimal_odds:.4f} <= 1 — market at or above par")

    f_star = (b * p - q) / b
    if f_star <= 0:
        return BinarySizingDecision(approved=False, kelly_fraction=f_star, rejection_reason=f"kelly fraction {f_star:.4f} <= 0 — no positive edge")

    kelly_size = kelly_fraction * f_star * bankroll
    pct_capped = min(kelly_size, max_position_pct * bankroll)
    final_size = min(pct_capped, max_position_usd)

    if final_size < min_position_usd:
        return BinarySizingDecision(
            approved=False,
            kelly_fraction=f_star,
            rejection_reason=f"sized position ${final_size:.2f} below minimum ${min_position_usd:.2f} — dust order",
        )

    return BinarySizingDecision(approved=True, position_size_usd=round(final_size, 2), kelly_fraction=f_star)


# ---------------------------------------------------------------------------
# Drawdown circuit breaker (shared by both asset classes)
# ---------------------------------------------------------------------------


class DrawdownMonitor:
    """Tracks peak equity and current drawdown, returns a position-scale
    factor in [0, 1] — smooth de-risking rather than binary on/off. Ported
    verbatim from risk_manager.py, including the hysteresis recovery rule
    (only un-halts once drawdown drops below half the soft limit)."""

    def __init__(self, soft_limit: float = 0.10, hard_limit: float = 0.20):
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self.peak_equity: float | None = None
        self.current_dd = 0.0
        self.halted = False

    def update(self, equity: float) -> float:
        if self.peak_equity is None:
            self.peak_equity = equity
        else:
            self.peak_equity = max(self.peak_equity, equity)

        self.current_dd = (self.peak_equity - equity) / self.peak_equity

        if self.current_dd >= self.hard_limit:
            self.halted = True
            return 0.0

        if self.halted and self.current_dd < self.soft_limit / 2:
            self.halted = False

        if self.halted:
            return 0.0

        if self.current_dd >= self.soft_limit:
            scale = 1.0 - (self.current_dd - self.soft_limit) / (self.hard_limit - self.soft_limit)
            return max(0.0, scale)

        return 1.0

    @property
    def summary(self) -> str:
        return f"DD={self.current_dd:.1%} | Peak=${self.peak_equity:,.0f} | Halted={self.halted}"
