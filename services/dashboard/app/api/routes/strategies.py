"""Strategy status + rolling Sharpe/Brier — queries
`validation.models` directly (StrategyRegistrationRow for current status,
ValidationResultRow for the metric history), the same tables Validation's
registry (Phase 3) writes."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import desc
from sqlalchemy.orm import Session

from dashboard.app.core.dependencies import require_any
from dashboard.app.db.session import get_db
from validation.models import StrategyRegistrationRow, ValidationResultRow

router = APIRouter(prefix="/strategies", tags=["strategies"])


@router.get("")
def list_strategies(db: Session = Depends(get_db), _=Depends(require_any)):
    registrations = db.query(StrategyRegistrationRow).all()
    result = []
    for reg in registrations:
        latest = (
            db.query(ValidationResultRow)
            .filter(ValidationResultRow.strategy_id == reg.strategy_id)
            .order_by(desc(ValidationResultRow.created_at))
            .first()
        )
        result.append(
            {
                "strategy_id": reg.strategy_id,
                "status": reg.status,
                "consecutive_failures": reg.consecutive_failures,
                "consecutive_passes": reg.consecutive_passes,
                "demotion_threshold": reg.demotion_threshold,
                "promotion_threshold": reg.promotion_threshold,
                "latest_metric": (
                    {
                        "metric_type": latest.metric_type,
                        "value": latest.value,
                        "threshold": latest.threshold,
                        "passed": latest.passed,
                        "window_start": latest.window_start.isoformat(),
                        "window_end": latest.window_end.isoformat(),
                    }
                    if latest
                    else None
                ),
            }
        )
    return result


@router.get("/{strategy_id}/history")
def strategy_validation_history(strategy_id: str, limit: int = 50, db: Session = Depends(get_db), _=Depends(require_any)):
    rows = (
        db.query(ValidationResultRow)
        .filter(ValidationResultRow.strategy_id == strategy_id)
        .order_by(desc(ValidationResultRow.created_at))
        .limit(limit)
        .all()
    )
    return [
        {
            "result_id": str(r.result_id),
            "metric_type": r.metric_type,
            "value": r.value,
            "threshold": r.threshold,
            "passed": r.passed,
            "resulting_status": r.resulting_status,
            "window_start": r.window_start.isoformat(),
            "window_end": r.window_end.isoformat(),
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
