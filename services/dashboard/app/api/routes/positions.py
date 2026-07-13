"""Read-only positions feed. Queries `risk_execution.models.PositionRow`
directly via the dashboard's sync session — no separate dashboard-owned
copy of position data, one table, read by two engines (async
Risk & Execution writes it, this sync route reads it)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import desc
from sqlalchemy.orm import Session

from dashboard.app.core.dependencies import require_any
from dashboard.app.db.session import get_db
from risk_execution.models import PositionRow

router = APIRouter(prefix="/positions", tags=["positions"])


def _serialize(row: PositionRow) -> dict:
    return {
        "position_id": str(row.position_id),
        "strategy_id": row.strategy_id,
        "legs": row.legs,
        "status": row.status,
        "opened_at": row.opened_at.isoformat(),
        "closed_at": row.closed_at.isoformat() if row.closed_at else None,
        "realized_pnl": float(row.realized_pnl),
        "unrealized_pnl": float(row.unrealized_pnl),
        "sizing_method": row.sizing_method,
        "risk_checks_passed": row.risk_checks_passed,
    }


@router.get("")
def list_positions(status: str | None = None, limit: int = 200, db: Session = Depends(get_db), _=Depends(require_any)):
    query = db.query(PositionRow)
    if status:
        query = query.filter(PositionRow.status == status)
    rows = query.order_by(desc(PositionRow.opened_at)).limit(limit).all()
    return [_serialize(r) for r in rows]


@router.get("/summary")
def positions_summary(db: Session = Depends(get_db), _=Depends(require_any)):
    open_rows = db.query(PositionRow).filter(PositionRow.status.in_(["open", "reduce_only"])).all()
    closed_rows = db.query(PositionRow).filter(PositionRow.status == "closed").all()

    return {
        "open_count": len(open_rows),
        "closed_count": len(closed_rows),
        "total_unrealized_pnl": float(sum((r.unrealized_pnl for r in open_rows), start=0)),
        "total_realized_pnl": float(sum((r.realized_pnl for r in closed_rows), start=0)),
        "by_strategy": _group_by_strategy(open_rows),
    }


def _group_by_strategy(rows: list[PositionRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.strategy_id] = counts.get(row.strategy_id, 0) + 1
    return counts
