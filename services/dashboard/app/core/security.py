"""JWT + password hashing — ported from Wissehr's backend/app/core/security.py.

**One substitution: `bcrypt` directly, not through `passlib`.** Wissehr
pins `passlib[bcrypt]==1.7.4`. Installing that against the bcrypt version
that actually resolves on Python 3.14 and running it (not assumed) throws
`AttributeError: module 'bcrypt' has no attribute '__about__'` immediately
followed by a checksum failure — passlib hasn't been released since
~2020 and its version-detection shim doesn't know about bcrypt's 4.0+ API.
Native `bcrypt.hashpw`/`checkpw` has no such issue (verified directly).
Same algorithm (bcrypt), same cost factor default, different — working —
wrapper. Everything else here (JWT create/decode, token shapes) is ported
unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import bcrypt
from jose import JWTError, jwt

from dashboard.app.core.config import settings


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=settings.access_token_expire_minutes))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.secret_key, algorithm=settings.algorithm)


def create_refresh_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.secret_key, algorithm=settings.algorithm)


def decode_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except JWTError:
        return None
