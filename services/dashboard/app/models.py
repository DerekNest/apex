"""Dashboard auth — `Operator`, a simplified version of Wissehr's
`Employee` model (backend/app/models/models.py). Wissehr's role set
(electrician/laborer/operator/foreman/office/shop) is specific to a field-
services company and irrelevant here; APEX's dashboard is a single-
operator system per ARCHITECTURE.md's design thesis, so the role enum is
trimmed to just OPERATOR (full access) and VIEWER (read-only) — kept as an
enum rather than removed entirely because the auth *pattern* (JWT +
bcrypt + role-gated route dependencies) is what's being reused from
Wissehr, and that pattern is built around role checks existing at all.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from common.db import Base


class OperatorRole(str, PyEnum):
    OPERATOR = "operator"
    VIEWER = "viewer"


class Operator(Base):
    __tablename__ = "operators"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(unique=True)
    hashed_password: Mapped[str]
    role: Mapped[str] = mapped_column(default=OperatorRole.OPERATOR.value)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
