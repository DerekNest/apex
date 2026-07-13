"""`require_role`/`require_operator` aren't used by any route yet (every
current dashboard route is read-only and just needs `require_any` — any
authenticated operator), but the mechanism itself should work before it's
trusted for whatever the first write-action ends up being. Exercised here
directly rather than waiting for a caller to prove it."""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from dashboard.app.core.dependencies import require_operator, require_role
from dashboard.app.core.security import get_password_hash
from dashboard.app.db.session import SessionLocal
from dashboard.app.models import Operator, OperatorRole

app = FastAPI()


@app.get("/needs-operator")
def needs_operator(current: Operator = Depends(require_operator)):
    return {"username": current.username}


@app.get("/needs-custom-role")
def needs_custom_role(current: Operator = Depends(require_role(["operator", "viewer"]))):
    return {"username": current.username}


client = TestClient(app)


def _seed(username: str, role: str) -> None:
    db = SessionLocal()
    try:
        db.query(Operator).filter(Operator.username == username).delete()
        db.commit()
        db.add(Operator(username=username, hashed_password=get_password_hash("pw"), role=role))
        db.commit()
    finally:
        db.close()


def _login(username: str) -> str:
    from dashboard.main import app as real_app

    auth_client = TestClient(real_app)
    resp = auth_client.post("/api/auth/login", data={"username": username, "password": "pw"})
    return resp.json()["access_token"]


def test_require_operator_allows_operator_role():
    _seed("rbac_operator", OperatorRole.OPERATOR.value)
    token = _login("rbac_operator")
    resp = client.get("/needs-operator", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


def test_require_operator_rejects_viewer_role():
    _seed("rbac_viewer", OperatorRole.VIEWER.value)
    token = _login("rbac_viewer")
    resp = client.get("/needs-operator", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403


def test_require_role_allows_any_listed_role():
    _seed("rbac_viewer2", OperatorRole.VIEWER.value)
    token = _login("rbac_viewer2")
    resp = client.get("/needs-custom-role", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


def test_no_token_rejected():
    resp = client.get("/needs-operator")
    assert resp.status_code == 401
