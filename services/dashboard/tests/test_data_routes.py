import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi.testclient import TestClient

from dashboard.app.core.security import get_password_hash
from dashboard.app.models import Operator
from dashboard.main import app
from risk_execution.models import PositionRow, RiskLimitRow, SignalRow
from validation.models import StrategyRegistrationRow, ValidationResultRow

client = TestClient(app)


def _auth_headers(username="data_routes_user"):
    from dashboard.app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(Operator).filter(Operator.username == username).delete()
        db.commit()
        db.add(Operator(username=username, hashed_password=get_password_hash("pw")))
        db.commit()
    finally:
        db.close()

    resp = client.post("/api/auth/login", data={"username": username, "password": "pw"})
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_positions_endpoint_requires_auth():
    resp = client.get("/api/positions")
    assert resp.status_code == 401


async def test_positions_endpoint_returns_seeded_position(session_factory):
    async with session_factory() as session:
        session.add(
            PositionRow(
                position_id=uuid.uuid4(),
                strategy_id="statarb",
                linked_signal_ids=[],
                legs=[{"symbol": "GS", "quantity": "-10"}],
                status="open",
                opened_at=datetime.now(timezone.utc),
                realized_pnl=Decimal("0"),
                unrealized_pnl=Decimal("125.50"),
                sizing_method="kelly_fraction_vol_scaled",
                risk_checks_passed=["strategy_status_live"],
            )
        )
        await session.commit()

    headers = _auth_headers()
    resp = client.get("/api/positions", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert any(p["strategy_id"] == "statarb" and p["unrealized_pnl"] == 125.5 for p in body)


async def test_positions_summary_aggregates_by_strategy(session_factory):
    async with session_factory() as session:
        for i in range(2):
            session.add(
                PositionRow(
                    position_id=uuid.uuid4(),
                    strategy_id="cross_market",
                    linked_signal_ids=[],
                    legs=[],
                    status="open",
                    opened_at=datetime.now(timezone.utc),
                    unrealized_pnl=Decimal("10.0"),
                    sizing_method="binary_kelly",
                    risk_checks_passed=[],
                )
            )
        await session.commit()

    headers = _auth_headers()
    resp = client.get("/api/positions/summary", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["by_strategy"].get("cross_market", 0) >= 2


async def test_strategies_endpoint_returns_status_and_latest_metric(session_factory):
    async with session_factory() as session:
        session.add(StrategyRegistrationRow(strategy_id="dash_test_strategy", status="live"))
        session.add(
            ValidationResultRow(
                result_id=uuid.uuid4(),
                strategy_id="dash_test_strategy",
                window_start=datetime.now(timezone.utc) - timedelta(days=7),
                window_end=datetime.now(timezone.utc),
                metric_type="sharpe",
                value=1.4,
                threshold=0.5,
                passed=True,
                consecutive_failures=0,
                resulting_status="live",
            )
        )
        await session.commit()

    headers = _auth_headers()
    resp = client.get("/api/strategies", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    row = next(s for s in body if s["strategy_id"] == "dash_test_strategy")
    assert row["status"] == "live"
    assert row["latest_metric"]["value"] == 1.4


async def test_risk_limits_endpoint_computes_utilization_pct(session_factory):
    async with session_factory() as session:
        session.add(
            RiskLimitRow(
                limit_id="dash_test_limit",
                scope="portfolio",
                scope_key="portfolio",
                limit_type="max_exposure",
                threshold=Decimal("1000"),
                current_utilization=Decimal("250"),
                breach_action="block",
            )
        )
        await session.commit()

    headers = _auth_headers()
    resp = client.get("/api/risk-limits", headers=headers)
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["limit_id"] == "dash_test_limit")
    assert row["utilization_pct"] == 25.0


async def test_signals_endpoint_filters_by_strategy(session_factory):
    async with session_factory() as session:
        session.add(
            SignalRow(
                signal_id=uuid.uuid4(),
                idempotency_key="dash-test-sig-1",
                strategy_id="regime_gated_tcn",
                strategy_version="1.0.0",
                generated_at=datetime.now(timezone.utc),
                legs=[{"symbol": "0xabc"}],
                confidence=0.8,
                statistical_basis={"type": "model_probability", "value": 0.6, "supporting_metrics": {}},
                horizon_seconds=86400.0,
                regime_context="quiet",
            )
        )
        await session.commit()

    headers = _auth_headers()
    resp = client.get("/api/signals", params={"strategy_id": "regime_gated_tcn"}, headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert all(s["strategy_id"] == "regime_gated_tcn" for s in body)
    assert any(s["regime_context"] == "quiet" for s in body)
