# APEX

[![CI](https://github.com/DerekNest/apex/actions/workflows/ci.yml/badge.svg)](https://github.com/DerekNest/apex/actions/workflows/ci.yml)

APEX is a paper-trading platform for equities pairs trading and prediction markets, built as five Python services that share PostgreSQL and Redis Streams, with a React dashboard. Market data comes in, strategies turn it into signals, and one service decides whether each signal is allowed to become an order. Equity orders go to an Alpaca paper account. There is no order placement for prediction markets: an approved signal is logged and goes no further.

The design rests on one rule: a strategy never authorizes its own trades. The validation service decides which strategies are live, and the risk and execution service is the only one that talks to the broker.

**This is an engineering project, and it has not shown a trading edge.** The pairs strategy comes from [StatisticalArbitrageEngine](https://github.com/DerekNest/StatisticalArbitrageEngine), whose corrected walk-forward test reports no demonstrated edge. The walk-forward check in this repo is a gate that exercises the promotion logic. It ignores costs and position sizing, and it runs on pairs that were chosen with hindsight, so its scores say nothing reliable about profitability.

## Services

Everything lives in [`services/`](services/), and the five services share the code in `services/common/`.

- `ingestion/` runs three separate processes (Alpaca quotes, Polymarket order books, news headlines) that publish market events to a Redis stream.
- `signal_service/` runs each strategy in its own OS process with a hard timeout, so a strategy that hangs is killed and restarted without affecting the others. There are three strategies: `StatArbStrategy` (pairs mean reversion), `CrossMarketStrategy` (equity pairs matched to Polymarket contracts) and `RegimeGatedTCNStrategy` (a small neural network on order-book data).
- `validation/` holds the strategy registry, which moves a strategy between candidate, validating, live, shadow and benched, and the walk-forward harness that feeds it.
- `risk_execution/` sizes each signal, checks it against the portfolio limits, places paper orders, and polls Alpaca for fills to realize profit and loss.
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


[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) is the original design document. [services/README.md](services/README.md) has the detailed setup notes, the history of each part and the bugs found along the way.

## Running it

You need Python 3.12 or newer, Node, and Docker for Postgres and Redis. Alpaca paper keys are needed for market data and orders. The news feed needs a newsapi.org key. The other parts run without any keys.

Start the databases and the dashboard API. The API creates the database tables, so start it before the other services.

```
cd services
docker compose up -d db redis dashboard-backend
```

Create a login, then start the web app on http://localhost:3000:

```
docker compose exec -T dashboard-backend python - <<'EOF'
from dashboard.app.core.security import get_password_hash
from dashboard.app.db.session import SessionLocal
from dashboard.app.models import Operator

db = SessionLocal()
db.add(Operator(username="you", hashed_password=get_password_hash("your-password")))
db.commit()
EOF

(cd dashboard/web && npm ci && npm run dev)
```

In another terminal, set up the Python services:

```
cd services
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp ingestion/.env.example .env    # then fill in the Alpaca keys
export DATABASE_URL="postgresql+asyncpg://apex:apex_dev@localhost:5432/apex"
```

Load price history and run the walk-forward gate, which is what can promote the pairs strategy to live. The other two strategies have no walk-forward run yet, so they stay candidates and are never sized:

```
.venv/bin/python -m ingestion.equities.backfill --years 6
.venv/bin/python -m validation.run_statarb_walk_forward
```

Then run each service in its own terminal, with the same `DATABASE_URL`:

```
.venv/bin/python -m validation.main
.venv/bin/python -m signal_service.main
.venv/bin/python -m risk_execution.main
.venv/bin/python -m ingestion.equities.main
.venv/bin/python -m ingestion.polymarket.main
.venv/bin/python -m ingestion.news.main
```

A Redis instance must be reachable at `REDIS_URL` (Wissehr's own
docker-compose.yml has no Redis service at all — added for APEX in
`apex/services/docker-compose.yml`, see "Running the dashboard" above).

The pairs strategy decides once per trading day, so expect few signals. A strategy that is still a candidate has its signals recorded and rejected, and the dashboard shows them without any position being opened.

## Tests

```
cd services
SKIP_PG_TESTS=1 .venv/bin/python -m pytest -q
```

That runs everything that does not need a database. CI runs the whole suite against Postgres 16 and builds the dashboard. To run the database tests locally, see the setup notes in [services/README.md](services/README.md), including the warning that the tests delete every row in the database they use.

## How a pairs trade is sized

- The hedge ratio is the slope of log(Y) on log(X), so each dollar of Y is held against that many dollars of X. It is fitted once and held fixed, in live trading and in the walk-forward test.
- A pair with fewer than five closed trades gets a fixed size of 1% of capital on the Y leg. After that the size comes from half-Kelly on the pair's own results.
- Alpaca does not allow fractional short sales. The short leg is rounded down to whole shares and the long leg shrinks with it. If the short leg rounds to zero, the pair is rejected.
- Open positions may use at most 80% of capital, counting both legs, and any one ticker can be in at most two open positions.

## Known limitations

- The walk-forward gate promotes a strategy to live after a single test year with a Sharpe ratio above 1.0. That is a low bar for the reasons given above.
- Demotion is not automatic. Trade returns are recorded for the decay monitor, and the function that turns them into a demotion is written and tested, but no running service calls it.
- The drawdown breaker compares equity with its peak, but the running service never adds profit or loss to its equity figure, so the breaker cannot trip today.
- News headlines are ingested and scored, and no strategy uses them yet.
- `CrossMarketStrategy` does not send a hedge ratio, so its two legs are sized at equal dollars. It also needs 40 trading days of live quotes before its first signal.
- If one leg of an entry fails at the broker after the other was accepted, the position is recorded, logged as an error and left for a person to fix.
- There is no scheduler for the backfill or the walk-forward run, and no database migrations.

## Implementation notes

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
