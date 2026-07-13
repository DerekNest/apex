"""Ported from Wissehr's backend/app/api/routes/auth.py, adapted to the
Operator model (no username-optional-for-field-workers branch — every
dashboard user logs in)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy.orm import Session

from dashboard.app.core.dependencies import get_current_operator
from dashboard.app.core.security import create_access_token, create_refresh_token, decode_token, verify_password
from dashboard.app.db.session import get_db
from dashboard.app.models import Operator

router = APIRouter(prefix="/auth", tags=["auth"])


class RefreshRequest(BaseModel):
    refresh_token: str


@router.post("/login")
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    operator = db.query(Operator).filter(Operator.username == form.username, Operator.active == True).first()  # noqa: E712

    if not operator or not verify_password(form.password, operator.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password")

    access_token = create_access_token({"sub": str(operator.id), "role": operator.role, "type": "access"})
    refresh_token = create_refresh_token({"sub": str(operator.id), "type": "refresh"})

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "operator_id": str(operator.id),
        "role": operator.role,
        "username": operator.username,
    }


@router.post("/refresh")
def refresh_access_token(body: RefreshRequest, db: Session = Depends(get_db)):
    payload = decode_token(body.refresh_token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token invalid or expired — please log in again")

    operator = db.query(Operator).filter(Operator.id == payload["sub"], Operator.active == True).first()  # noqa: E712
    if not operator:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Operator not found or deactivated")

    return {
        "access_token": create_access_token({"sub": str(operator.id), "role": operator.role, "type": "access"}),
        "token_type": "bearer",
    }


@router.get("/me")
def get_me(current: Operator = Depends(get_current_operator)):
    return {"id": str(current.id), "username": current.username, "role": current.role}
