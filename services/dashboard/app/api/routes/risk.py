"""Risk limit utilization — queries `risk_execution.models.RiskLimitRow`
directly (config + current utilization snapshots, per ARCHITECTURE.md §3)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from dashboard.app.core.dependencies import require_any
from dashboard.app.db.session import get_db
from risk_execution.models import RiskLimitRow

router = APIRouter(prefix="/risk-limits", tags=["risk"])


@router.get("")
def list_risk_limits(db: Session = Depends(get_db), _=Depends(require_any)):
    rows = db.query(RiskLimitRow).all()
    return [
        {
            "limit_id": r.limit_id,
            "scope": r.scope,
            "scope_key": r.scope_key,
            "limit_type": r.limit_type,
            "threshold": float(r.threshold),
            "current_utilization": float(r.current_utilization),
            "utilization_pct": round(float(r.current_utilization) / float(r.threshold) * 100, 1) if r.threshold else 0.0,
            "breach_action": r.breach_action,
            "updated_at": r.updated_at.isoformat(),
        }
        for r in rows
    ]
