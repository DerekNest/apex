# APEX services: detailed notes

Start with the [project README](../README.md) for what APEX is and how to run it.
This page keeps the longer setup notes, the history of each phase and the bugs
found along the way. Results of past runs are recorded as they were seen at the
time and are not reproduced by CI.

Five services, sharing `common/`:

- `ingestion/` (Phase 1) — three independent processes (`equities`,
  `polymarket`, `news`) publishing normalized `MarketEvent`s onto a Redis
  Streams bus. See ARCHITECTURE.md §1.1.
- `signal_service/` (Phase 2) — the strategy plugin architecture: a
  `Strategy` ABC, a per-strategy worker-pool supervisor with hard-timeout
  hang protection (ARCHITECTURE.md §1.2), and three strategies
  (`StatArbStrategy`, `CrossMarketStrategy`, `RegimeGatedTCNStrategy`) plus
  a from-scratch K-Means regime classifier.
- `validation/` (Phase 3) — the strategy registry state machine
  (CANDIDATE/VALIDATING/LIVE/SHADOW/BENCHED, §2.4/§4) backed by real
  Postgres tables, a strategy-agnostic walk-forward harness
  (`walk_forward.py`, ported fold-splitting/stitching) with a StatArb-
  specific fold backtester built on top of it, Sharpe/Brier scoring, and
  a decay monitor (Redis-backed rolling window) that records returns;
  nothing calls its demotion check yet.
- `risk_execution/` (Phase 4) — the sole broker-credential holder
  (ARCHITECTURE.md §1.4): `RiskGate` unifies two real, independently-
  ported Kelly sizers (equity spread-Kelly + binary-market Kelly) and one
  shared drawdown circuit breaker + correlated-group tracker across both
  asset classes, `ExecutionEngine` places the resulting paper orders via
  Alpaca, and `config.py` carries the two live-execution flags (default
  `False`, real operational/legal-prerequisite comments) the mandate
  named as a hard requirement.
- `dashboard/` (Phase 5) — FastAPI + sync SQLAlchemy + JWT auth ported
  directly from Wissehr's conventions (ARCHITECTURE.md §1.5), reading the
  SAME Postgres tables Validation and Risk & Execution already write
  (`app/api/routes/{positions,strategies,risk,signals}.py`) through a
  *sync* engine against the *same* `common.db.Base` metadata every other
  (async) service uses — one shared table registry, two engine styles.
  `app/ws.py` is the live-push bridge (§1.5's "lightweight WebSocket
  bridge off the Redis Streams consumer group"). `dashboard/web/` is a
  Vite + React 18 + TanStack Query + Tailwind dense trading-desk frontend,
  `api/client.ts` ported from Wissehr's exact token-refresh pattern.

**All five services now have running `main.py` processes and are wired
end-to-end**: `ingestion` publishes `MarketEvent`s → `signal_service`
dispatches them to every strategy and publishes any resulting `Signal`
onto a new `signals` stream → `risk_execution` durably records every
signal, checks its strategy's status with `validation`'s registry, runs
`RiskGate`, and (when approved) executes → `dashboard` reads all of it.
Verified by actually running all three non-ingestion processes against a
real Postgres and Redis with synthetic `MarketEvent`s injected onto the
bus — not just written and assumed to work — see "Running the full
pipeline" below for exactly what that does and doesn't produce today.
See each module's docstring for what's ported from the reference repos
vs. built fresh, and why.

`common/` holds everything every service shares: bus, contracts, rate
limiting, structured logging, the `Signal`/`ValidationResult`/
`Position`/`RiskLimit` contracts, the Postgres engine/session setup, the
ported StatArb spread math and batch signal generator, the ported Kelly
sizing math, TF-IDF engine, and the TCN model/pipeline.

## Setup

```
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp ingestion/.env.example .env   # read from the directory you run in; fill in ALPACA_*, NEWS_API_KEY, etc.
```

Everything is run and tested from this directory (`apex/services/`), not
from inside `ingestion/`, `signal_service/`, or `validation/` — that's what
makes `common.*` imports resolve the same way for every service.

The `validation/`, `ingestion/`, `risk_execution/` and `dashboard/` tests
need a real Postgres. The first three read
`TEST_DATABASE_URL` (default `postgresql+asyncpg://apex:apex_dev@localhost:55432/apex`),
and the dashboard's app reads `DATABASE_URL` (default
`postgresql://apex:apex_dev@localhost:55432/apex`).
Locally:

```
docker run -d --name apex-postgres-test -e POSTGRES_USER=apex \
  -e POSTGRES_PASSWORD=apex_dev -e POSTGRES_DB=apex \
  -p 127.0.0.1:55432:5432 postgres:16-alpine
```

Set `SKIP_PG_TESTS=1` to skip those tests cleanly (e.g. no Docker
available) — everything else still runs.

**Careful — `apex-postgres-test` (`:55432`) is disposable, tests wipe it,
never point real/keepable work at it.** The test suite's conftest fixtures
(`validation/tests/conftest.py`, `ingestion/tests/conftest.py`, etc.)
delete every row from the tables they touch — `daily_bars` included — as
teardown, every single test run. This has actually destroyed real data
twice: Phase 5 (a hand-seeded `strategy_id="statarb"` row silently
corrupted a later test's expectations, since `StrategyRegistry.register()`
is deliberately idempotent and just left it alone) and Phase 6 (a real
6-year/22-symbol Alpaca backfill plus the first-ever `statarb`
CANDIDATE→LIVE promotion, both erased by running `pytest` right after,
because the backfill had been pointed at `:55432` instead of the real `db`
service). Point anything you want to keep at docker-compose's `db`
(`:5432`, `docker compose up -d db`) — never `:55432`. If you must use
`:55432` for a one-off manual check, clean up anything you seeded before
running the suite again.

## Running the dashboard

```
docker compose up db redis dashboard-backend
cd dashboard/web && npm install && npm run dev
```

Or without Docker: point `DATABASE_URL`/`REDIS_URL` at whatever Postgres/
Redis you have running and `uvicorn dashboard.main:app --reload` directly
from `apex/services/` (needs `apex/services/` on the path, same as every
other service — run it from there, not from inside `dashboard/`).

No operators exist until you create one. The dashboard's own default
database is the test one on `:55432`, so set
`DATABASE_URL=postgresql://apex:apex_dev@localhost:5432/apex` (no
`+asyncpg`: the dashboard uses a sync driver) before running this:

```python
from dashboard.app.db.session import SessionLocal
from dashboard.app.models import Operator
from dashboard.app.core.security import get_password_hash

db = SessionLocal()
db.add(Operator(username="you", hashed_password=get_password_hash("your-password")))
db.commit()
```

## Running the full pipeline

```
export DATABASE_URL="postgresql+asyncpg://apex:apex_dev@localhost:5432/apex"   # docker-compose's `db` service (see below) — NOT :55432, see "Careful:" below
export REDIS_URL="redis://localhost:6379/0"

# Tables are created by the dashboard backend (or, for the validation tables
# only, by backfill.py). Start the backend once before these.
.venv/bin/python -m validation.main       # registers statarb/cross_market/regime_gated_tcn
.venv/bin/python -m signal_service.main   # consumes market-events, dispatches, publishes signals
.venv/bin/python -m risk_execution.main   # consumes signals, gates, executes, persists
```

**What you'll actually see if you feed this real (or synthetic) market
data.** `validation/main.py` only registers strategies at CANDIDATE — it
doesn't itself promote them. Left alone, signals genuinely flow end-to-
end and land in Postgres — you'll see them in the dashboard's signal feed
— but `risk_execution` correctly rejects every one of them with `"strategy
status is candidate — signal logged, not sized"`, and zero positions get
created. That's not a wiring bug; it's ARCHITECTURE.md's core guarantee
("confidence is never sufficient authorization") holding under real load,
not just in a unit test. Verified exactly this behavior by running all
three processes against a real Postgres/Redis and injecting synthetic
`MarketEvent`s onto the bus: `RegimeGatedTCNStrategy` produced 17 real
signals (the actual TCN checkpoint running inference, not a mock), all 17
correctly recorded and correctly rejected, zero errors in any of the three
processes' logs, and the dashboard's `/api/signals` returned them with
real edge/EV numbers attached.

As of Phase 6, `statarb` *can* actually leave CANDIDATE — see "Backfilling
historical bars" below. Run that first if you want to see a LIVE strategy's
signals hit the next gate (fills/`equity_stats`) instead of the
CANDIDATE-status one.

As of Phase 7, `RiskGate` looks up real `equity_stats` from
`EquityStatsTracker` (see "Fills tracking" below) instead of a hardcoded
`None`. A pair needs `min_trades` (default 5) closed trades before those
stats exist. Until then a LIVE strategy's pair is **bootstrap-sized**: a
fixed 1% of capital on the Y leg (`bootstrap_notional_pct`, a policy
default, not a validated number), still subject to the drawdown breaker,
the dust floor and every other gate. The short leg has to be whole
shares, so a pair whose short leg costs more than its share of that 1%
is rejected until capital or the percentage is raised. An earlier version rejected every
equity signal without stats, which was a deadlock — a pair can only
build a trade history by trading — and this README wrongly said the
second trade onward would size. A pair with enough history and no wins
is rejected by Kelly; one that has never lost stays at bootstrap size.
Prediction-market signals (`RegimeGatedTCNStrategy`) never needed
`equity_stats` and clear sizing on their own; those then hit
`PolymarketExecutionClient`'s deliberate `NotImplementedError` (logged as
"approved but not submitted," not silently dropped).

## Backfilling historical bars (Phase 6)

Populates `daily_bars` from Alpaca and runs the real walk-forward harness
against it — the only way `statarb` (or any strategy) can leave CANDIDATE
for real, since `validation/main.py` alone never promotes anything.

```
export DATABASE_URL="postgresql+asyncpg://apex:apex_dev@localhost:5432/apex"   # docker-compose's `db` service (see below) — NOT :55432, see "Careful:" below
export ALPACA_API_KEY=...
export ALPACA_API_SECRET=...

.venv/bin/python -m ingestion.equities.backfill --years 6   # deep backfill, ~1500 bars x 22 symbols
.venv/bin/python -m ingestion.equities.backfill --incremental   # top up from latest stored bar; run this instead once seeded

.venv/bin/python -m validation.run_statarb_walk_forward   # runs walk_forward.py for real, records ValidationResults
```

Verified for real: 6yr/22-symbol backfill → 33,132 rows in `daily_bars`;
`run_statarb_walk_forward` scored 3 folds above the threshold and `statarb`
transitioned `candidate → live` in
`strategy_status_history` — confirmed by querying Postgres directly, not
just reading the log line that claims it. The fold scores are not
evidence of an edge; see "Known gaps" for why they are not quoted here. `SHARPE_PASS_THRESHOLD = 1.0` in
`run_statarb_walk_forward.py` is a first-cut policy default, not a number
that exists anywhere else in this codebase or ARCHITECTURE.md — see that
module's docstring.

No scheduler runs any of this automatically — ARCHITECTURE.md §4's nightly
re-fit cadence isn't wired to cron/systemd anywhere in this repo. Run it by
hand (or point your own external cron at `--incremental` + the
walk-forward command) until that scheduler gets built.

## Fills tracking (Phase 7)

Closes the gap right after Phase 6: a strategy can be LIVE, but until
this, nothing tracked what actually happened to an order after it was
submitted. `risk_execution.main`'s `run()` now starts `fills_poller.py`'s
`poll_loop` alongside the existing bus consumers automatically — no
separate process to start, just `python -m risk_execution.main` as
before. It polls every pending `OrderRow` via `GET /v2/orders/{id}`
(`fills_poll_interval_s`, default 30s), populates real
`PositionLeg.entry_price` on entry fills, and realizes PnL + closes the
`Position` once every leg of a close has filled — feeding both
`EquityStatsTracker` (per-pair Kelly inputs) and `DecayMonitor` (which
records the return; nothing acts on it yet) from the real result. An entry
whose orders all die without a fill is closed as never opened.

**Schema note if you already ran Phase 6 against a real `db` instance
before this phase**: `fills` gained a required `broker_order_id` column
and a new `orders` table was added. This repo has no migration framework
(`common/db.create_all` only creates *missing* tables — see that module's
docstring), so an existing `fills` table from before Phase 7 needs a
manual `ALTER TABLE fills ADD COLUMN broker_order_id VARCHAR;` (plus a
unique constraint) before this will work; a fresh instance doesn't need
this, `create_all` handles it.

Verified end-to-end against a real Alpaca paper fill (open→fill→close→
realize, a real GS/C spread, real realized PnL) — see the "Known gaps"
entry above for the exact numbers and the three live-discovered bugs this
run caught and fixed (fractional short-sell rejection, an orphaned-order
bug, and a Postgres FK-ordering bug invisible to every unit test).

## Running ingestion

A Redis instance must be reachable at `REDIS_URL` (Wissehr's own
docker-compose.yml has no Redis service at all — added for APEX in
`apex/services/docker-compose.yml`, see "Running the dashboard" above).

```
.venv/bin/python -m ingestion.equities.main
.venv/bin/python -m ingestion.polymarket.main
.venv/bin/python -m ingestion.news.main
```

## Testing

```
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Bus and decay-monitor tests run against `fakeredis`, not a real Redis.
`RegimeGatedTCNStrategy`'s tests load the real trained checkpoint
(`signal_service/strategies/data/tcn_weights.pt`) directly. The database
tests need the Postgres described above (or `SKIP_PG_TESTS=1`).

Non-obvious things worth knowing if you extend this:

- **fakeredis's async `XREADGROUP` does not honor `block=`** — it resolves
  an empty read instantly instead of actually blocking. Without the small
  `asyncio.sleep(0.01)` yield on an empty read in `common/bus.py`'s
  `EventBus.consume`, the consumer loop live-locks the event loop at 100%
  CPU under fakeredis specifically (a real Redis server blocking
  server-side doesn't hit this) — cost about ten minutes to isolate the
  first time, logged here so it doesn't happen twice.
- **Naming: nothing in this tree may be named `signal`** — Python's stdlib
  `signal` module is used internally by `asyncio` (and directly by the
  worker-pool supervisor's SIGKILL handling), so a package/module named
  `signal` shadows it and breaks asyncio in ways that look unrelated
  (`AttributeError: module 'signal' has no attribute 'getsignal'`). The
  service is `signal_service/`, not `signal/`, for exactly this reason.
- **A raw UUID foreign key isn't a mapped SQLAlchemy relationship** —
  `StrategyStatusHistoryRow.validation_result_id` references
  `ValidationResultRow.result_id` by value, not via `relationship()`, so
  SQLAlchemy's unit-of-work has no way to know the history-row insert must
  happen after the validation-result-row insert. It sometimes emitted them
  in the wrong order and Postgres rejected the dangling FK. Fixed with an
  explicit `session.flush()` between the two `session.add()` calls in
  `validation/registry.py` — worth remembering if you add another table
  that references one written earlier in the same transaction.
- **`Sharpe = mean/std` blows up on near-zero variance, not just exactly-zero**
  — a floating-point return series that's constant "in spirit" (e.g.
  `[0.001] * 10`) rarely has an exactly-zero `std()` due to representation
  error, so a `std() == 0` guard misses it and produces a spuriously
  enormous Sharpe. `validation/metrics.py`'s `annualized_sharpe` uses an
  epsilon threshold instead — caught by its own test suite.
- **A portfolio-exposure check must run AFTER sizing, not before** —
  `risk_execution/risk_gate.py`'s original ordering checked existing
  exposure against the cap before computing how much notional the new
  signal would even add, so a position that would itself push the
  portfolio over the cap sailed through right up until the position after
  it. Fixed by sizing first, then checking existing-plus-new against the
  cap — caught by a test with exposure already at 79% of an 80% cap.
- **`passlib` is unmaintained and breaks on `bcrypt>=4.0`** — Wissehr pins
  `passlib[bcrypt]==1.7.4`; installing it against whatever bcrypt actually
  resolves on a current Python throws `AttributeError: module 'bcrypt' has
  no attribute '__about__'` immediately followed by a checksum failure the
  moment you try to hash anything, because passlib's version-detection
  shim predates bcrypt's 4.0 API and hasn't been updated (no releases
  since ~2020). Confirmed by actually running it, not assumed from a
  changelog. `dashboard/app/core/security.py` calls `bcrypt.hashpw`/
  `checkpw` directly instead — same algorithm, no passlib in the
  dependency chain at all.
- **One shared SQLAlchemy `Base`, two engines** — `dashboard/app/db/base.py`
  re-exports `common.db.Base` rather than declaring its own the way
  Wissehr's `app/db/base.py` does, specifically so the dashboard's *sync*
  session can query tables Validation/Risk & Execution declared against
  their *async* engines. Worked cleanly in practice: `Base.metadata`
  isn't tied to sync or async, only the engine/session wrapped around it
  is — confirmed by `Base.metadata.create_all(bind=sync_engine)` in
  `dashboard/main.py` successfully creating every table every other
  service had already declared.
- **`redis==8.0.1`'s async client can raise `TimeoutError` on a
  `BLOCK`-ing `XREADGROUP` that finishes empty, instead of returning
  `None`** — discovered running the real end-to-end pipeline for the
  first time (every prior test used `fakeredis`, which doesn't have this
  behavior at all). Isolated with a minimal reproduction outside this
  codebase: a single blocking `XREADGROUP` against a real, otherwise-idle
  Redis raises `redis.exceptions.TimeoutError` right at the moment the
  block period elapses, rather than resolving to a nil response. That
  exception is a distinct class from Python's builtin `TimeoutError` (not
  a subclass — confirmed before catching it, to avoid also swallowing
  unrelated asyncio timeouts). `common/bus.py`'s `EventBus.consume` now
  catches it and treats it exactly like an empty read, which is what it
  functionally is. Every prior phase's tests looked green because none of
  them ever ran a real blocking read against real Redis for long enough
  to hit this — worth remembering that `fakeredis` and a real server can
  diverge in ways only a real integration run surfaces.

## Known gaps, tracked rather than silently worked around

- **RESOLVED (Phase 6):** historical daily-bar ingestion didn't exist, so
  no strategy could ever reach LIVE for real. `ingestion/equities/backfill.py`
  (deep + `--incremental` modes, upserts into the new `daily_bars` table)
  and `validation/run_statarb_walk_forward.py` (the walk_forward →
  StrategyRegistry connector that didn't exist before either) close this.
  Run once against real Alpaca data: 6 years / 22 symbols backfilled
  (33,132 rows), 3 folds scored, and `statarb` moved `candidate → live` in
  `strategy_status_history`.
  **The fold Sharpe ratios from that run have been removed from this page
  because they are not evidence of an edge.** The harness has no
  transaction costs and no position sizing, and books each trade's whole
  P&L on its exit day. Its fixed pair list was chosen with hindsight, and
  at the time it included EQR/ESS, which the risk gate would never have
  traded. The original
  StatisticalArbitrageEngine has withdrawn its own published figures and
  now reports no demonstrated edge. A single fold above 1.0 is all it
  takes to promote a strategy here, so LIVE means "passed this gate" and
  nothing stronger.
  No cron/scheduler runs the nightly re-fit ARCHITECTURE.md §4
  calls for either; `--incremental` exists for when one does, but building
  that scheduler is separate, larger work than this backfill job.
  Also worth knowing: the full pair-screening universe
  (`pair_screener.py`, 101 tickers / 8 sectors) was never ported into this
  codebase — the Phase 6 mandate's claim of "~118 stocks / 10 sectors" was
  off; corrected after reading the actual reference file rather than
  trusting the number. Only the fixed 22-ticker/15-pair universe
  (`live_ranked_pairs.csv`) is backfilled and tradeable today.
- `polymarket-ingest`'s scanner doesn't currently fetch recent trade
  history (only order-book depth), so `RegimeGatedTCNStrategy`'s
  `trade_intensity` and `vwap_deviation` features are structurally zero
  until that's extended. See `common/tcn_pipeline.py`'s module docstring.
- The regime-gating policy in `regime_gated_tcn.py` (block on "volatile",
  allow otherwise) is a Phase 2 default, not a validated rule — nothing
  ever paired a regime gate with this model, since the classifier itself
  didn't exist anywhere before this phase.
- **RESOLVED:** `CrossMarketStrategy` had no exit logic at all — only ever
  emitted directional entries, never a close, unlike `StatArbStrategy`.
  Confirmed this wasn't a porting gap: arbiter's original
  orchestrator.py/presignal.py have no exit concept either (a one-shot
  advisory tool, never a full position-lifecycle system). Closed with a
  deliberate, new policy (not a port, flagged as such in the module
  docstring): close on whichever fires first of the equity z-score
  reaching `ZSCORE_PRESIGNAL_CEIL` (thesis confirmed), the matched
  Polymarket contract's price falling back below `POLY_PROB_MIN` (thesis
  invalidated), or a time-stop at `half_life_days / 2`. Someone could
  reasonably design this differently — it's a policy choice, not a
  discovered fact.
- `risk_execution/execution.py`'s `PolymarketExecutionClient` deliberately
  raises `NotImplementedError` rather than placing real orders — Polymarket
  execution needs on-chain wallet infrastructure (key custody, USDC
  funding, gas, CLOB order signing) this phase doesn't build. The
  `ENABLE_LIVE_POLYMARKET_EXECUTION` flag exists and defaults `False` per
  the mandate's requirement, but flipping it today still hits the
  `NotImplementedError` — the flag is a deliberate stop, not a working
  live path yet.
- **RESOLVED (Phase 7):** `risk_execution` didn't track real fills —
  `PositionLeg.entry_price` was a hardcoded `Decimal("0")` placeholder,
  and `equity_stats` was always `None`. Closed by: fixing a real
  correctness bug found while reading the code (`Direction.FLAT`/close
  signals from `StatArbStrategy`'s real entry/exit/stop state machine
  were silently mishandled as new short entries — `execution.py`/`main.py`
  now look up the matching open `Position` and submit real closing
  orders); `fills_poller.py` (REST polling of `GET /v2/orders/{id}` —
  Alpaca's trade-updates WebSocket exists and is generally recommended,
  but not used here, see that module's docstring for the three
  codebase-specific reasons); `OrderRow`/`FillRow.broker_order_id` for
  idempotent fill tracking; `EquityStatsTracker` (per-pair trailing
  win/loss, Redis-backed like `DecayMonitor`) feeding real `equity_stats`
  into `RiskGate`; `DecayMonitor` finally wired to a real fills feed.
  **Verified end-to-end against a real Alpaca paper fill** — a real GS/C spread was opened
  (GS bought @ $1053.96, C shorted @ $138.78), both entry fills landed
  and populated real `entry_price` values, a close signal was submitted
  and both close fills landed (GS sold @ $1052.91, C bought back @
  $138.89), the `Position` transitioned to `closed` with
  `realized_pnl = -43.4351...` — confirmed independently via direct
  Postgres queries against `positions`/`orders`/`fills`, and the number
  checks out exactly by hand (GS leg: 37.80488×(1052.91−1053.96) ≈
  −$39.70; C leg, short: −34×(138.89−138.78) ≈ −$3.74; sums to the
  realized figure). `EquityStatsTracker` and `DecayMonitor` both updated
  from this real trade.
  **Two more real, live-discovered bugs got fixed along the way** (the
  close-signal/FLAT-handling bug above was the first): (1) Alpaca rejects
  fractional quantities on any order that *opens or extends* a short
  ("fractional orders cannot be sold short", confirmed against the live
  API) — `_execute_equity` now floors short-leg quantities to whole
  shares; discovered because the first live attempt filled a real,
  unintended 37.8-share GS position that had to be manually flattened.
  (2) `_execute_equity` used to bail on the first failed leg, silently
  orphaning any leg that had already been submitted — exactly what
  produced bug (1)'s stray position. Fixed to attempt every leg regardless
  and report a `partial` result so a naked leg gets tracked, not dropped.
  A third bug — `OrderRow`'s FK-ordering against `PositionRow` needing an
  explicit `session.flush()`, the same class of issue already documented
  in `validation/registry.py` — was invisible to every unit test because
  the test double never populated `submitted_orders`; fixed in both the
  code and the test fake once the real `ExecutionEngine` exposed it live.
  The first `min_trades` trades on any given pair can't be Kelly-sized,
  since `EquityStatsTracker` needs realized trades to have *already*
  happened — they are bootstrap-sized instead (see "Running the full
  pipeline").
- **FIXED after a code check (Dec 2026)** — five bugs in sizing and trade
  flow, each with a regression test:
  1. *Pairs were not hedged.* `size_equity_position` set `shares_x =
     shares_y * hedge_ratio`, but the hedge ratio is the slope of
     log(Y) on log(X), so it scales dollars, not shares. The GS/C trade
     above shows it: ~$39.8k long GS against ~$4.7k short C. Sizing now
     takes the X leg's price and holds `hedge_ratio` dollars of X per
     dollar of Y. **That recorded trade was therefore mostly a long GS
     position, not a spread.**
  2. *No equity pair could ever start trading* — the stats deadlock,
     fixed by bootstrap sizing (above).
  3. *The live strategy lost track of its positions.* `StatArbStrategy`
     marked a pair open the moment it emitted an entry, before the risk
     gate ruled on it. Risk & Execution now records open positions in
     Redis (`common/position_state.py`) and the strategy reconciles
     against that before each decision; it also adopts open positions
     after a restart.
  4. *Every buy-NO Polymarket signal was rejected* — sized with the YES
     probabilities, so Kelly came out negative. The NO contract is now
     sized on its own probability and price.
  5. *Live did not match what was validated.* Live re-fit the hedge
     ratio daily; validation fits it on the train window and holds it.
     Both now go through `common.spread_model.fixed_hedge_spread`, live
     refits every 252 bars while flat (or on a restart while flat), and
     the strategy is seeded from
     `daily_bars` at startup instead of needing 40 live trading days.
     Run `ingestion.equities.backfill --incremental` before starting
     `signal_service`.
  A second review of those fixes (also Dec 2026) found and fixed more:
  - Rounding a short leg down to whole shares broke the new dollar hedge,
    and at bootstrap size could round it to zero and leave the long leg
    open alone. Both legs now shrink together, or the pair is rejected.
  - The exposure cap counted only the Y leg when opening but released both
    legs when closing. It now counts both and releases what it recorded.
  - Exposure lived only in memory, so a restart reset it to zero. It is
    rebuilt from the open positions in Postgres at startup, as is the
    Redis position state. A second entry on an open pair is refused.
  - An entry that the broker rejected or expired stayed "open" forever.
  - A restarted strategy refitted the hedge ratio under an open position.
  - When pairs sharing a ticker completed on the same quote, only the
    first one's signal was evaluated that day.
  - `CrossMarketStrategy` had the same phantom-position bug as
    `StatArbStrategy`, and EQR/ESS was traded in validation while being
    blacklisted at the risk gate.
  Still open: the ported entry rule can re-enter the day after a stop-out
  while |z| is still above the stop level. `RiskGate.equity` is never
  updated with realized P&L, so the drawdown breaker cannot trip.
  `check_and_record_decay` is never called, so nothing demotes a LIVE
  strategy automatically. A worker respawned after a hang is re-seeded with
  the bars loaded when `signal_service` started, so restart the service
  (after an incremental backfill) if that happens long after startup. If
  one entry leg fills and the other dies at the broker, the position needs
  manual review.
- The dashboard's `Operator` role is trimmed to `operator`/`viewer`, and
  nothing currently distinguishes them — every route uses `require_any`
  (any authenticated operator). `require_role`/`require_operator` are
  built and tested (`dashboard/tests/test_rbac.py`) but unused until the
  first write-action exists to actually gate.
- There are no automated tests for the frontend. CI type-checks and builds
  it. The one manual look at the rendered pages found a bug (leg symbols
  showing as a bare "/"), which is fixed.
- `docker compose up db redis dashboard-backend` was actually run, not
  just written on faith — all three came up healthy and `/health` and
  `/api/auth/login` both responded correctly against the containerized
  Postgres. One real finding from doing that: the first build was
  **9.56GB**, almost entirely `torch`'s CUDA/GPU dependency chain
  (`nvidia-cublas` alone was 542MB) pulled in on a build machine with no
  GPU — `torch`'s default PyPI wheel doesn't discriminate. Fixed in
  `dashboard/Dockerfile` by installing the CPU-only build from PyTorch's
  own wheel index *before* `requirements.txt` (PEP 440 matches the
  resulting `2.12.1+cpu` against the plain `==2.12.1` pin, so the later
  install sees it as already satisfied and doesn't pull the GPU build over
  it) — down to **2.87GB**. Rebuilt and re-verified after the change, not
  just reasoned about: `torch.__version__` reports `2.12.1+cpu` and
  `torch.cuda.is_available()` is `False` inside the container, and the
  full health/auth flow still responds correctly through it.
