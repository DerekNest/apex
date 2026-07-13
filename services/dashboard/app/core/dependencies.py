"""RBAC dependencies — ported from Wissehr's backend/app/core/dependencies.py,
trimmed to APEX's two-role set (OPERATOR/VIEWER vs. Wissehr's six-role
field-services set) and renamed employee -> operator throughout.
`get_db` is imported from db/session.py (the single canonical version —
see that module's docstring for the Wissehr inconsistency this avoids).
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from dashboard.app.core.config import settings
from dashboard.app.db.session import get_db
from dashboard.app.models import Operator

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def get_current_operator(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Operator:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
        operator_id = payload.get("sub")
        if operator_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    operator = db.query(Operator).filter(Operator.id == operator_id).first()
    if operator is None or not operator.active:
        raise credentials_exception
    return operator


def require_role(allowed_roles: list[str]):
    def role_checker(current: Operator = Depends(get_current_operator)) -> Operator:
        if current.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Operation not permitted")
        return current

    return role_checker


def require_any(current: Operator = Depends(get_current_operator)) -> Operator:
    return current


def require_operator(current: Operator = Depends(require_role(["operator"]))) -> Operator:
    return current
