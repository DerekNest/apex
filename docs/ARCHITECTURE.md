# APEX — Architecture Document (Phase 0)

Status: DRAFT — for review before Phase 1 begins
Scope: service boundaries, data contracts, state placement, revalidation cadence, failure modes.
No implementation code in this document.

---

## 0. Design thesis

The product is the loop, not any one model:

```
ingest → signal → validate → risk-gate → (paper) execute → monitor → re-validate
```

Everything in this doc exists to make one guarantee enforceable in code, not just
in convention: **a strategy's own confidence is never sufficient authorization to
size capital.** Confidence is a field on a `Signal`. Authorization is a decision
made by the Validation service and enforced by the Risk service, and no other
service is allowed to place an order.

That guarantee is what drives most of the boundary decisions below — several
services exist purely to make it *structurally* true (can't be bypassed by
forgetting a check) rather than *conventionally* true (relies on every strategy
author remembering a rule).

---

## 1. Service boundaries

```
                         ┌─────────────────────────────────────────┐
                         │              EVENT BUS (Redis Streams)   │
                         └─────────────────────────────────────────┘
        ▲  MarketEvent            ▲  Signal              ▲  StrategyStatus
        │  FeedHealthEvent        │                       │  ValidationResult
        │                         │                       │
┌───────┴────────┐       ┌────────┴────────┐      ┌───────┴─────────┐
│  INGESTION      │       │  SIGNAL         │      │  VALIDATION      │
│  (per source,   │       │  (strategy      │      │  (walk-forward   │
│  isolated procs)│       │   runtime)      │      │   gate + decay   │
│                 │       │                 │      │   monitor)       │
│ - equities-ingest      │ - StatArb        │      │                  │
│ - polymarket-ingest    │ - CrossMarket    │      │ registry:        │
│ - news-ingest (TF-IDF) │ - RegimeGatedTCN │      │ CANDIDATE→       │
└─────────────────┘       └────────┬────────┘      │ VALIDATING→      │
                                    │ Signal          │ LIVE/SHADOW/     │
                                    │ (all, incl.     │ BENCHED          │
                                    │  shadow strats)  └───────┬──────────┘
                                    ▼                          │ status
                         ┌─────────────────┐                   │ changes
                         │  RISK &          │◄──────────────────┘
                         │  EXECUTION       │
                         │  (sole broker    │───► Alpaca (paper / live-gated)
                         │   caller)        │
                         └────────┬────────┘
                                  │ Position/Fill/RiskLimit events
                                  ▼
                     ┌─────────────────────────┐
                     │  POSTGRES (durable)       │
                     │  + REDIS (hot cache)       │
                     └───────────┬────────────────┘
                                 │
                     ┌───────────┴────────────┐
                     │  DASHBOARD API (FastAPI) │──► React (Wissehr stack)
                     └───────────────────────────┘
                                 │
                     ┌───────────┴────────────┐
                     │  ALERTING (Discord)      │  subscribes to bus +
                     │                          │  Postgres audit events
                     └──────────────────────────┘
```

### 1.1 Ingestion — one process per source, not one shared module

Equities, Polymarket, and news each get their own process/deployable unit
(`equities-ingest`, `polymarket-ingest`, `news-ingest`), all publishing a
normalized `MarketEvent` onto the same bus.

**Why separate processes, not a shared ingestion module:**
- Independent failure domains. A Polymarket outage or an Alpaca rate-limit
  backoff must not stall or crash the other feed. If these lived in one
  process/event loop, a hung HTTP call on one source can starve the other.
- Independent auth/rate-limit lifecycles. Alpaca and Polymarket have
  unrelated auth schemes, rate limits, and reconnect semantics — conflating
  them into one module means every change to one risks the other.
- Independent restart/backoff policy. `equities-ingest` restarting on a
  crash shouldn't restart `polymarket-ingest`.
- Each publishes `FeedHealthEvent` (up/degraded/down) so downstream
  consumers (strategies, dashboard) can react to *partial* data loss instead
  of silently trading on stale data.

### 1.2 Signal — one runtime host, strategies isolated within it

All strategies run inside one `signal` service (not one process per
strategy) because they share read access to the same event bus and mostly
share the same lifecycle (subscribe to `MarketEvent`, emit `Signal`), and
running dozens of tiny services for what may end up being 3–8 strategies is
operational overhead without a corresponding safety benefit.

**But** each strategy executes inside its own supervised invocation with two
independent protections, because two different failure modes need two
different mechanisms:

- *Exceptions* are caught at a task-level boundary: logged with full
  context, counted against that strategy's error budget, and do not crash
  the signal service or affect other strategies.
- *Hangs* (a blocking call, an infinite loop, a stalled network read inside
  strategy code) are **not** caught by a try/except — a synchronous
  blocking call inside a shared asyncio event loop stalls every other
  strategy sharing that loop no matter how the call site is wrapped,
  because `try/except` only fires once control returns, and a hang by
  definition never returns control. So strategy invocations are not run as
  bare async tasks in the signal service's own event loop: each is
  dispatched to a small worker pool (one OS process per pool slot, sized to
  strategy count) with a hard wall-clock timeout enforced by the
  *supervisor*, from outside the strategy's own code. On timeout, the
  supervisor kills that worker (SIGKILL, not a cooperative cancel — a hung
  worker isn't cooperating) and respawns a fresh one. A timeout counts
  against the same error budget as an exception.

This means "strategies share one signal service" is true at the
deployment/ops level — one thing to build, deploy, and monitor — but every
individual invocation still runs in its own OS process, which is what makes
the hard-kill possible. This is a deliberate asymmetry versus ingestion:
ingestion is isolated at the **process** level for the whole service's
lifetime because it talks to flaky external networks and needs independent
restart/backoff; strategies get **per-invocation** process isolation from a
shared pool because the failure mode is "bad code, possibly hanging," not
"unreliable network," and running a dozen permanently-separate long-lived
services for what may end up being 3–8 strategies would be deploy/ops
overhead without a corresponding safety benefit — the timeout-enforcing
pool gets the hang protection without that overhead.

**Strategy interface contract (detailed in Phase 2, named here for
boundary purposes):** every strategy implements `on_market_event(event) ->
Signal | None`. It has **no** reference to the execution client, the broker
SDK, or the risk service — those imports simply don't exist in the
`signal` service's dependency graph. This is what makes "no strategy code
may call the execution layer directly" structurally true rather than a
lint rule.

### 1.3 Validation — the gate, as its own service

Validation is not a library called by Risk; it's a standalone service that
owns the **strategy registry** (the source of truth for whether a
strategy's signals are currently allowed to size capital) and continuously
re-scores every registered strategy.

**Why its own service, not a shared module inside Risk:**
- It needs its own schedule (nightly full walk-forward re-fit + continuous
  intraday decay monitoring, §4) independent of the request-driven
  Risk/Execution path.
- It's the one place strategy statistics (Sharpe, Brier, accuracy) are
  computed. If this logic lived inside each strategy or inside Risk, it
  would be tempting to let a strategy self-report a number "just this
  once." As a separate service with its own datastore of realized
  outcomes, a strategy physically cannot write its own grade.
- Risk/Execution only ever reads `StrategyStatus` (LIVE / SHADOW /
  BENCHED) — it doesn't re-derive it. One writer, many readers.

### 1.4 Risk & Execution — the sole broker caller

This is the only service holding Alpaca (and, gated, Polymarket order
placement) credentials for order entry. It:
1. Consumes `Signal` events from the bus.
2. Checks the emitting strategy's current `StrategyStatus` from Postgres/Redis
   (not trusting a flag on the signal itself).
3. If `SHADOW` or `BENCHED`: logs the signal, does not size it.
4. If `LIVE`: runs it through position sizing + portfolio-level constraint
   checks (§Phase 4, out of scope for this doc beyond the `RiskLimit`
   contract) and, if it clears, places the paper order.

Combining risk and execution into one service (rather than a separate
`risk-check` service in front of an `execution` service) is deliberate:
splitting them would require either (a) execution trusting a risk
service's approval token, which reintroduces a bypassable boundary, or (b)
a distributed transaction between the two to avoid a signal being approved
by risk but never executed or double-executed. Keeping them as one service
with an internal function boundary avoids that class of bug entirely, at
the cost of a slightly larger service. Given this is a single-operator
paper-trading system, that tradeoff favors correctness over independent
scalability.

### 1.5 Dashboard

FastAPI + PostgreSQL + React + Docker, matching the Wissehr Field Ops
conventions (once the actual Wissehr skeleton is pasted in, Phase 5 will
map onto it directly rather than re-deriving folder structure / auth /
Docker Compose layout from scratch). Dashboard is read-only against
Postgres for historical views and subscribes to Redis pub/sub (or a
lightweight WebSocket bridge off the Redis Streams consumer group) for
live position/PnL/regime updates. It never writes to Postgres itself except
for its own auth/session state (again reusing the Wissehr pattern) — all
trading-relevant state is written by Risk/Execution and Validation.

### 1.6 Alerting

Not a service so much as a subscriber pattern reused from `sports-arb-bot`
(BettingPros signal → Discord webhook). It subscribes to specific bus
events and Postgres row changes (strategy demotions, risk-limit breaches,
feed-down events, execution errors) and fires Discord webhooks. Kept as a
thin subscriber, not embedded in Validation/Risk, so alert routing/format
can change without touching the services that generate the underlying
events.

---

## 2. Data contracts

These are the schemas strategies and services are written against. Field
sets are frozen at the "core" level — strategy-specific detail is
namespaced into a typed sub-object (`statistical_basis`), never added as ad
hoc top-level fields, so new strategies never require a migration to the
core `Signal`/`Position`/`RiskLimit` tables.

All timestamps UTC, ISO-8601. All monetary values in the account's base
currency as `Decimal`, never `float`, once we get to money math in Phase 4.

### 2.1 `Signal`

```python
class Instrument(BaseModel):
    symbol: str
    asset_class: Literal["equity", "prediction_market"]
    venue: Literal["alpaca", "polymarket"]

class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"          # explicit "no trade" signal, still logged

class SignalLeg(BaseModel):
    instrument: Instrument
    direction: Direction
    weight: float | None = None   # relative sizing/hedge weight within a
                                   # spread — e.g. the Kalman-filter hedge
                                   # ratio for a StatArb pair leg; None for
                                   # single-instrument directional signals

class StatisticalBasisType(str, Enum):
    ZSCORE = "zscore"                    # e.g. StatArb spread z-score
    MODEL_PROBABILITY = "model_probability"  # e.g. TCN forecast prob
    BRIER_CALIBRATED = "brier_calibrated"    # post-calibration confidence
    TEXT_SIGNAL_SCORE = "text_signal_score"  # TF-IDF-derived score

class StatisticalBasis(BaseModel):
    type: StatisticalBasisType
    value: float
    supporting_metrics: dict[str, float]  # e.g. {"half_life_days": 4.2,
                                           #        "hedge_ratio": 0.83}

class Signal(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    signal_id: UUID              # deterministic, not uuid4() — see below
    idempotency_key: str         # same value as signal_id today; kept as a
                                  # distinct named field so Postgres can
                                  # carry a unique constraint on intent, not
                                  # by accident of signal_id's current impl
    source_event_id: UUID | None # the MarketEvent that triggered this
                                  # signal, if any — schedule-triggered
                                  # strategies may have none
    strategy_id: str             # stable slug, e.g. "statarb.pair.KO_PEP"
    strategy_version: str        # semver of the strategy implementation
    generated_at: datetime
    legs: list[SignalLeg]        # always a list — one entry for a
                                  # directional signal, 2+ for a spread/
                                  # pair. No union type: single shape
                                  # whether the signal is one instrument or
                                  # many, so it's a plain JSON array in
                                  # Postgres and doesn't need a
                                  # discriminated-union validator to query,
                                  # index, or join against later.
    confidence: float = Field(ge=0.0, le=1.0)   # calibrated, not raw model
                                                  # output — see §2.4
    statistical_basis: StatisticalBasis
    horizon: timedelta          # expected holding period, informs risk sizing
    regime_context: str | None  # regime label if strategy is regime-gated,
                                 # else None
```

Invariant: `confidence` is never read as authorization anywhere downstream.
It's stored, displayed, and used as a *sizing input once a strategy is
already LIVE* — never as the reason a strategy becomes LIVE.

**Idempotency, not just uniqueness.** `signal_id` is not a fresh `uuid4()`
minted at emit time — it's deterministic:
`uuid5(namespace=strategy_id, name=source_event_id)`, or for
schedule-triggered strategies with no source event,
`uuid5(namespace=strategy_id, name=f"{strategy_version}:{generated_at
.isoformat()}")` at whatever bucket granularity the strategy fires on.
This matters because of how bus redelivery works (§3.1): if a consumer
crashes after evaluating a `MarketEvent` but before acking it, a PEL
reclaim redelivers that same event, the strategy runs again, and it must
produce the *same* `signal_id` — not a new one — or Risk/Execution has no
way to distinguish a legitimate second signal from a bus-level retry of
the first. `signals` carries a unique constraint on `signal_id` in
Postgres, and Risk/Execution's ingest path is `INSERT ... ON CONFLICT
(signal_id) DO NOTHING` before it ever evaluates whether to size the
signal — so a redelivered signal is a no-op, not a double-sized position.
This is the same failure class the mandate already flagged for correlated
exposure across strategies (§2.3) — duplicate risk arriving sideways —
just arriving via bus redelivery instead of two strategies overlapping on
one underlying, and it gets the same rigor rather than being treated as a
lesser concern because it's "just infra."

### 2.2 `Position`

```python
class PositionStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    REDUCE_ONLY = "reduce_only"   # forced by a risk breach or feed outage —
                                    # new entries blocked, exits still allowed

class PositionLeg(BaseModel):
    instrument: Instrument
    quantity: Decimal            # signed: + long, - short
    entry_price: Decimal
    current_price: Decimal | None

class Position(BaseModel):
    position_id: UUID
    strategy_id: str             # attribution only — sizing was Risk's call
    linked_signal_ids: list[UUID]
    legs: list[PositionLeg]      # 1 leg directional, 2+ for spread/pairs
    status: PositionStatus
    opened_at: datetime
    closed_at: datetime | None
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    sizing_method: str            # e.g. "kelly_fraction_vol_scaled"
    risk_checks_passed: list[str] # which RiskLimit ids were evaluated,
                                    # for audit reconstruction
```

### 2.3 `RiskLimit`

```python
class RiskScope(str, Enum):
    STRATEGY = "strategy"
    INSTRUMENT = "instrument"
    CORRELATED_GROUP = "correlated_group"  # e.g. same underlying across
                                              # a stat-arb pair AND a
                                              # cross-market signal
    PORTFOLIO = "portfolio"

class RiskLimitType(str, Enum):
    MAX_EXPOSURE = "max_exposure"
    MAX_DRAWDOWN = "max_drawdown"
    MAX_CORRELATED_EXPOSURE = "max_correlated_exposure"
    KELLY_CAP = "kelly_cap"

class BreachAction(str, Enum):
    BLOCK = "block"          # reject the new position entirely
    REDUCE = "reduce_only"   # existing positions in scope go reduce-only
    ALERT_ONLY = "alert_only"

class RiskLimit(BaseModel):
    limit_id: str
    scope: RiskScope
    scope_key: str              # strategy_id, symbol, correlated_group_id,
                                  # or "portfolio"
    limit_type: RiskLimitType
    threshold: Decimal
    current_utilization: Decimal
    breach_action: BreachAction
```

`CORRELATED_GROUP` exists specifically for the scenario named in the
mandate: a StatArb pair and a CrossMarket signal both exposed to the same
underlying must be evaluated against a shared exposure cap, not two
independent per-strategy caps that silently sum to double the intended
risk. Grouping is config, not inferred — Phase 4 will need an explicit
correlated-group mapping (e.g. by underlying symbol / sector), which is a
Risk-layer concern, not something strategies declare about themselves.

### 2.4 `StrategyRegistration` / `ValidationResult` (supporting contracts)

Named here because Risk and Signal both depend on their existence, even
though full validation logic is Phase 3.

```python
class StrategyStatus(str, Enum):
    CANDIDATE = "candidate"     # registered, not yet validated
    VALIDATING = "validating"   # walk-forward run in progress
    LIVE = "live"                # passing gate, signals sized
    SHADOW = "shadow"            # signals generated + logged, not sized
    BENCHED = "benched"          # signal generation itself paused

class ValidationResult(BaseModel):
    result_id: UUID
    strategy_id: str
    window_start: datetime
    window_end: datetime
    metric_type: Literal["sharpe", "brier", "accuracy"]
    value: float
    threshold: float
    passed: bool
    consecutive_failures: int    # for the demotion rule, §4
    resulting_status: StrategyStatus
```

`confidence` on a `Signal` is the strategy's own calibrated output;
`ValidationResult.value` is the harness's independently computed,
ground-truth score against realized outcomes. These are never the same
number, and the schema keeps them in different objects owned by different
services so they can't be conflated.

---

## 3. Where state lives

**Postgres — durable, transactional, audit-grade:**
- `signals` (append-only; every emitted signal, including shadow-mode ones)
- `positions`, `fills`
- `strategy_registry` + `strategy_status_history` (every transition, with
  the `ValidationResult` that caused it)
- `validation_results` (full history, not just latest)
- `risk_limits` (config + utilization snapshots)
- `alerts_sent` (idempotency — don't re-fire the same Discord alert on
  every polling tick)

Justification: everything above is either money-adjacent (positions,
fills) or needs to answer "why did this happen six months from now"
(signals, validation history, status transitions). That's a durability and
queryability requirement, not a latency one — Postgres is correct here and
there's no case in this list where an in-memory or eventually-consistent
store is an improvement.

**Redis — hot-path, ephemeral-tolerant:**
- Latest price / order-book snapshot per instrument (read on every signal
  evaluation; re-querying Postgres per tick would be needless load on the
  durable store)
- Current regime label (written by the K-Means classifier consumer, read
  by `RegimeGatedTCNStrategy` and the dashboard)
- Rolling intraday Sharpe/Brier windows used for the **continuous decay
  monitor** (§4) — cheap to recompute, doesn't need Postgres durability
  since the authoritative periodic score still gets written there
- Rate-limit / circuit-breaker counters for Alpaca and Polymarket clients
- The event bus itself (Redis Streams, see below), plus pub/sub for
  pushing live updates to the dashboard's WebSocket layer

Justification: this is all data where losing it on a Redis restart is
recoverable (recompute from Postgres/re-subscribe to feeds) and where
sub-millisecond read latency matters because it's on the path of every
incoming market event, not just periodic batch jobs.

**Event bus: Redis Streams, not Kafka, not Postgres LISTEN/NOTIFY.**

- *Not Kafka*: Kafka's value proposition (partitioned high-throughput
  topics, consumer-group rebalancing across a broker cluster) doesn't match
  this system's actual load — one equities feed, one Polymarket feed, one
  news feed, feeding maybe a handful of strategies. Running Zookeeper/KRaft
  and a broker cluster for that throughput is pure operational overhead for
  a single-operator system: more moving parts to monitor, patch, and debug
  at 2am, for throughput headroom that will never be used.
- *Not Postgres LISTEN/NOTIFY*: no message durability (a subscriber that's
  down misses the notification entirely, no replay), an 8KB payload limit
  per notification, and no consumer-group semantics — every service that
  wants to independently track its own consumption offset (Signal service,
  Validation service, Dashboard bridge, Alerting subscriber all reading the
  same `Signal` stream at their own pace) would need to build that
  bookkeeping on top of NOTIFY by hand.
- *Redis Streams*: gives consumer groups (each service tracks its own
  offset), at-least-once delivery with acknowledgment, bounded replay via
  `XRANGE`, and — critically — it's infrastructure this system already
  needs for the hot-path cache above, so choosing it as the bus doesn't add
  a new operational dependency, it reuses one. That's the deciding factor
  given the "correctness and low operational overhead, not enterprise
  throughput" requirement.

### 3.1 Consumer group delivery guarantees (PEL handling)

Choosing Redis Streams for consumer-group semantics isn't free — "each
service tracks its own offset" needs an explicit reclaim policy, or a
crashed consumer's in-flight messages sit unacked forever and are never
reprocessed. Every consumer (Signal, Validation's realized-outcome
listener, the Dashboard bridge, Alerting) follows the same contract:

1. Read via `XREADGROUP` under a group name specific to that service
   (`signal-service`, `validation-service`, ...), never plain `XREAD` —
   `XREAD` has no pending-entries tracking at all.
2. Only `XACK` after the event is fully processed *and* any resulting
   write (e.g. a `Signal` row) is durably committed — not before.
3. On startup, before reading new entries, run `XPENDING` for that
   consumer group and reclaim (`XCLAIM`) any entries idle past a threshold
   (e.g. 30s) that were left unacked by a previous, now-dead instance of
   the same service.
4. A background reaper task per service runs `XAUTOCLAIM` periodically
   (not just at startup) to catch entries orphaned by a mid-session crash,
   not only a restart.
5. A max-redelivery count (default 5) is tracked per entry; past that, the
   entry moves to a dead-letter stream (`{stream}:dlq`) instead of being
   reclaimed forever, and fires a Discord alert — failing five
   reprocessing attempts is a bug to look at, not something to retry
   indefinitely.

This is also why deterministic, idempotent signal generation (§2.1) is
load-bearing rather than a nice-to-have: reclaim-and-redeliver is a normal,
expected part of this bus's operation, not a rare edge case, so "processing
the same event twice must be safe" is a correctness requirement for every
consumer, not just Risk/Execution.

If real-world load ever exceeds what a single Redis instance comfortably
streams (it won't at this strategy/instrument count), the migration path
is Kafka later — the bus is accessed through a thin internal publish/
subscribe interface in each service specifically so that swap doesn't
require touching strategy or service logic.

---

## 4. Walk-forward re-validation cadence

Two distinct mechanisms, at different cost/frequency points:

**1. Full walk-forward re-validation (authoritative, scheduled)**
- Runs on a schedule per strategy type, not globally uniform — equities
  StatArb pairs re-fit/re-score nightly after market close (rolling
  trailing window, reusing the existing walk-forward harness — window
  length is whatever the ported harness already uses, e.g. the same
  lookback StatisticalArbitrageEngine's harness used; not re-deriving this,
  porting it); Polymarket/TCN strategies re-score on a shorter cycle
  (e.g. every 4–6 hours, since prediction markets move faster and have
  shorter-lived edges) — exact cadence per strategy type is a config value,
  not hardcoded, so it can be tuned once real data is flowing.
- Writes a `ValidationResult` row per run. This is the number that can
  promote a strategy from `VALIDATING`/`SHADOW` back to `LIVE`.

**2. Continuous live decay monitor (cheap, real-time)**
- As paper fills land, a rolling trailing-N-trade (or trailing-N-day)
  Sharpe/Brier is maintained in Redis and recomputed on every fill — this
  is *not* a full walk-forward re-fit, just a live performance tripwire
  against the strategy's already-validated model.
- This is what catches fast decay between scheduled full re-validations —
  a strategy shouldn't be able to bleed for a full day before anyone
  notices just because the authoritative re-fit is nightly.

**Demotion rule:** if a strategy's score (from either mechanism) falls
below its configured floor for **N consecutive re-validation windows**
(N configurable per strategy, default 3) — not a single bad window, to
avoid flapping on noise — its `strategy_status` transitions `LIVE →
SHADOW`. In shadow mode it keeps generating and logging signals (so its
`ValidationResult` history keeps accumulating and Risk keeps refusing to
size it) and a Discord alert fires via the sports-arb-bot pattern with the
strategy id, the metric, the threshold, and the consecutive-failure count.

**Promotion rule (asymmetric, deliberately stricter):** a `SHADOW`
strategy does not auto-promote back to `LIVE` the moment it has one good
window — it requires M consecutive passing windows (default higher than
the demotion N, e.g. 5) *and* is promoted to `VALIDATING` rather than
directly to `LIVE`, running one more full walk-forward pass before
`LIVE`. This asymmetry (fast to demote, slow to re-promote) is intentional:
the cost of a bad strategy sizing capital is higher than the cost of a
recovered strategy sitting in shadow a little longer than strictly
necessary.

`BENCHED` (signal generation itself paused, distinct from `SHADOW` which
still generates signals) is reserved for the error-budget case (§1.2) —
repeated exceptions, not performance decay — and for manual operator
action.

---

## 5. Failure modes

Principle: **isolate to the smallest scope that contains the failure; the
core loop (bus, Postgres, Risk/Execution) is the one thing that must never
go down.** A single strategy or a single feed degrading must be
containable without operator intervention; the correlated-risk and
execution safety guarantees must hold even in a degraded state.

**Polymarket feed drops mid-session**
`polymarket-ingest` detects the outage (timeout/reconnect failure),
publishes `FeedHealthEvent(source=polymarket, status=down)`, and enters
backoff/retry independently of everything else. `CrossMarketStrategy` and
`RegimeGatedTCNStrategy` (if its regime classifier depends on Polymarket
data) subscribe to feed health and stop emitting new signals — not by
polling staleness themselves, but by reacting to the health event — while
existing open positions that depend on that feed are flagged and pushed to
`REDUCE_ONLY` by Risk (new entries blocked, exits still allowed, since
exiting doesn't require live Polymarket pricing in the same way opening
a new spread does — exact exit-pricing behavior is a Phase 4 detail).
Equities and news ingestion, and any purely-equities strategy like StatArb,
are entirely unaffected. Discord alert fires on the health-event
transition.

**Alpaca rate-limits us**
Correction from the original draft of this section: it assumed the
existing `StatisticalArbitrageEngine` Alpaca client had proven rate-limit
handling to port as-is. On inspection, `live_trader.py`'s `AlpacaClient`
is a bare `requests` wrapper with no retry, backoff, or token-bucket logic
at all (`raise_for_status()` and let the caller's `try/except` deal with
it) — there was nothing to reuse. This wasn't a gap unique to that repo
either: `sports-arb-bot`'s equivalent is a flat `time.sleep(0.5)` between
requests, not real backoff. So rate-limit handling for the Alpaca client
gets built fresh in Phase 1 — a token bucket sized to Alpaca's documented
per-endpoint limits, with exponential backoff on 429s — rather than
ported. The rest of this section's reasoning still holds regardless of
whose backoff logic is underneath: orders that hit a rate-limit backoff
are queued in Risk/Execution rather than dropped; if the queue depth or
wait time exceeds a threshold, new position-opening signals are paused
while close/reduce orders are still prioritized through the backoff queue
first. Alert fires if backoff persists past a threshold.

**Event bus / Redis is down**
This is the highest-blast-radius failure in this architecture — Redis is
simultaneously the bus, the hot-price cache, and the decay monitor's
rolling-window store — and it deserves to be spelled out explicitly rather
than left implicit:
- *Ingestion*: publish calls fail; each ingestion process buffers
  `MarketEvent`s in a small bounded local queue and retries with backoff.
  If the outage outlasts the buffer, the oldest events are dropped (market
  data, not orders — a dropped tick is a gap in the historical record, not
  a lost trade) and an alert fires directly via the Discord webhook
  client, which is a plain HTTP call with no Redis dependency, so alerting
  itself survives a bus outage.
- *Signal*: nothing new arrives to evaluate, so no new signals are
  generated. Inherently safe on its own — no new signals means no new
  capital gets sized — but it's an availability cost: the system is
  temporarily blind to new opportunities while the bus is down.
- *Risk/Execution*: no new signals arrive either, so no new positions
  open. The real exposure is to *already-open* positions: their circuit
  breakers (max drawdown, correlated exposure) normally price off the
  Redis cache. On detecting bus degradation (failed reads / a health-check
  ping), Risk/Execution falls back to polling Alpaca/Polymarket directly
  via REST for the small, bounded set of currently open positions'
  underlying prices — bypassing the bus entirely for this one path — so
  drawdown circuit breakers stay live even while the bus is down. This is
  a deliberate, narrowly-scoped exception to "Risk/Execution only reads
  from Redis/Postgres": direct-to-broker polling is used only for
  existing-position risk monitoring during a declared bus outage, not as a
  general alternate data path.
- *Decay monitor*: its rolling Sharpe/Brier windows live in Redis and are
  lost on a hard crash (mitigated by enabling Redis AOF persistence, so a
  clean process restart recovers them — a full data-loss event like a disk
  failure can still wipe them). On reconnect, the monitor treats an empty
  window as "rebuild," not "clean," and reconstructs its rolling state
  from the trailing fills already durably stored in Postgres before
  resuming — the same "cheap to recompute" property that justified keeping
  it in Redis at all (§3) doubles as its own recovery path.
- Accepted risk, called out rather than left silent: this design runs a
  single Redis instance, a single point of failure for the bus. At
  single-operator/paper-trading scale, Sentinel or a replica set is
  deferred rather than built now. If Redis uptime becomes a real problem,
  that's the first infra upgrade to make — nothing above depends on
  single-instance Redis specifically, the fallback behaviors are the same
  whether Redis is down for a ten-second restart or a longer outage.

**A strategy throws during signal generation**
Caught at the per-strategy task boundary inside the Signal service (§1.2),
logged with `strategy_id`, `strategy_version`, the input event, and full
stack trace (structured log, tied back to the "reconstruct six months
later" requirement). Counted against that strategy's error budget;
sustained errors trigger the same `LIVE → SHADOW`/`BENCHED` transition
path as a statistical decay, with its own Discord alert distinguishing
"errored out" from "underperformed." Other strategies' tasks are
unaffected — this is the entire reason strategies are task-isolated rather
than sharing a single evaluation loop.

**Risk/Execution service is down**
Ingestion and Signal keep running — signals are still generated,
validated against currently-cached `StrategyStatus`, and persisted to
`signals` in Postgres, so nothing is lost, it's just not acted on. No new
orders are placed. Existing Alpaca paper positions are unaffected (they
live at the broker, not in our process). Dashboard surfaces an explicit
"execution offline" state rather than silently showing stale positions as
current.

**Validation service is down**
Strategies **fail static, not fail open**: whatever `StrategyStatus` was
last durably written to Postgres remains in effect. A strategy that was
`LIVE` stays `LIVE` (Risk keeps sizing it against its last-known-good
status) rather than either auto-promoting or auto-demoting just because
the grader is offline. No new promotions or demotions happen until
Validation resumes. This is a deliberate choice: the alternative
(fail-closed, force everything to `SHADOW` the moment Validation is
unreachable) sounds safer but would mean a transient Validation restart
takes the whole book flat, which is its own operational risk. Alert fires
if Validation downtime exceeds a threshold, since prolonged downtime does
mean strategies are running without a live decay check.

---

## 6. What I need from you before Phase 1 can actually port anything

This doc assumes the following exist and work as described; Phase 1 will
port them rather than rederive them, but I need the actual code/interfaces
to do that correctly:

1. **Alpaca client** from StatisticalArbitrageEngine — auth flow, rate-limit
   handling, and whatever paper-account order/data interface you're
   already using.
2. **Walk-forward harness** — the actual validation code from
   StatisticalArbitrageEngine, so Validation ports it rather than
   reimplementing walk-forward logic that then produces different numbers.
   (That repo has since withdrawn the Sharpe ratio this document used to
   quote and reports no demonstrated edge.)
3. **TF-IDF text-signal pipeline** from Arbiter, plus whatever Polymarket
   client it already uses.
4. **Discord webhook alerting code** from sports-arb-bot — the exact
   pattern to reuse for Validation/Risk alerts.
5. **Wissehr FastAPI + Postgres + React + Docker skeleton** — folder
   structure, auth pattern, Docker Compose layout — so Phase 5 maps onto
   it directly instead of inventing new conventions that then diverge from
   your existing production stack.
6. Confirmation on the two config values I've left as defaults above:
   demotion threshold N=3 consecutive failed windows, promotion threshold
   M=5 consecutive passed windows. These are cheap to change later since
   they're config, not structural, but I picked defaults to keep this doc
   concrete.

---

## 7. Explicit non-goals of this document

- No sizing math (Kelly fraction formula, drawdown circuit-breaker
  thresholds) — that's Phase 4, and depends on risk limits you configure.
- No strategy internals (Kalman filter parameters, TCN architecture,
  K-Means cluster count) — those are ported as-is in Phase 2, this doc
  only defines the `Signal` contract they must emit.
- No live-execution-flag mechanics beyond noting it exists — Phase 4 will
  spec the explicit config flag, default-false, and the operational/legal
  checklist comment for prediction markets specifically, as required.
- No deployment topology (single box vs. multiple, k8s vs. Compose) beyond
  "reuse Wissehr's Docker conventions" — that's Phase 5 once the Wissehr
  skeleton is in hand.
- No Redis high-availability topology (Sentinel/replica set) — single
  instance is an accepted risk at this scale, called out explicitly in §5
  rather than silently assumed away.
