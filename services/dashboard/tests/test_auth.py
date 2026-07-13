from fastapi.testclient import TestClient

from dashboard.app.core.security import get_password_hash
from dashboard.app.models import Operator, OperatorRole
from dashboard.main import app

client = TestClient(app)


def _seed_operator_sync(username="derek", password="s3cret-pw", role=OperatorRole.OPERATOR.value, active=True):
    # dashboard/main.py's app uses the sync engine (dashboard.app.db.session)
    # directly, not the session_factory fixture (which is async) — seed
    # through the same sync path the app itself queries through.
    from dashboard.app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(Operator).filter(Operator.username == username).delete()
        db.commit()
        db.add(Operator(username=username, hashed_password=get_password_hash(password), role=role, active=active))
        db.commit()
    finally:
        db.close()


def test_health_endpoint():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_login_success_returns_tokens():
    _seed_operator_sync(username="login_ok", password="correct-horse")
    resp = client.post("/api/auth/login", data={"username": "login_ok", "password": "correct-horse"})
    assert resp.status_code == 200
    body = resp.json()
    assert "access_token" in body and "refresh_token" in body
    assert body["role"] == "operator"


def test_login_wrong_password_rejected():
    _seed_operator_sync(username="login_bad", password="correct-horse")
    resp = client.post("/api/auth/login", data={"username": "login_bad", "password": "wrong"})
    assert resp.status_code == 401


def test_login_inactive_operator_rejected():
    _seed_operator_sync(username="login_inactive", password="pw", active=False)
    resp = client.post("/api/auth/login", data={"username": "login_inactive", "password": "pw"})
    assert resp.status_code == 401


def test_me_endpoint_requires_valid_token():
    resp = client.get("/api/auth/me")
    assert resp.status_code == 401

    _seed_operator_sync(username="login_me", password="pw")
    login_resp = client.post("/api/auth/login", data={"username": "login_me", "password": "pw"})
    token = login_resp.json()["access_token"]

    me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_resp.status_code == 200
    assert me_resp.json()["username"] == "login_me"


def test_refresh_token_issues_new_access_token():
    _seed_operator_sync(username="login_refresh", password="pw")
    login_resp = client.post("/api/auth/login", data={"username": "login_refresh", "password": "pw"})
    refresh_token = login_resp.json()["refresh_token"]

    refresh_resp = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
    assert refresh_resp.status_code == 200
    assert "access_token" in refresh_resp.json()


def test_refresh_with_access_token_rejected():
    _seed_operator_sync(username="login_refresh2", password="pw")
    login_resp = client.post("/api/auth/login", data={"username": "login_refresh2", "password": "pw"})
    access_token = login_resp.json()["access_token"]  # wrong token type for /refresh

    refresh_resp = client.post("/api/auth/refresh", json={"refresh_token": access_token})
    assert refresh_resp.status_code == 401
