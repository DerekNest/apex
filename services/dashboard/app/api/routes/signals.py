"""Recent signal feed — queries `risk_execution.models.SignalRow`
(the durable, append-only signal log added at the start of this phase,
see risk_execution/signal_store.py)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import desc
from sqlalchemy.orm import Session

from dashboard.app.core.dependencies import require_any
from dashboard.app.db.session import get_db
from risk_execution.models import SignalRow

router = APIRouter(prefix="/signals", tags=["signals"])


@router.get("")
def list_signals(strategy_id: str | None = None, limit: int = 100, db: Session = Depends(get_db), _=Depends(require_any)):
    query = db.query(SignalRow)
    if strategy_id:
        query = query.filter(SignalRow.strategy_id == strategy_id)
    rows = query.order_by(desc(SignalRow.generated_at)).limit(limit).all()
    return [
        {
            "signal_id": str(r.signal_id),
            "strategy_id": r.strategy_id,
            "strategy_version": r.strategy_version,
            "generated_at": r.generated_at.isoformat(),
            "legs": r.legs,
            "confidence": r.confidence,
            "statistical_basis": r.statistical_basis,
            "horizon_seconds": r.horizon_seconds,
            "regime_context": r.regime_context,
            "received_at": r.received_at.isoformat(),
        }
        for r in rows
    ]
