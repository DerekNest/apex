"""Re-exports common.db.Base rather than declaring a second one.

Wissehr's own `app/db/base.py` declares its own `Base`. Here, the
dashboard's sync session needs to query tables Validation and Risk &
Execution already declared against `common.db.Base` (StrategyRegistrationRow,
PositionRow, RiskLimitRow, SignalRow, ...) — a second DeclarativeBase would
create a second, disconnected metadata registry that `Base.metadata.create_all()`
wouldn't know about those tables through, and `dashboard/app/models.py`'s
`Operator` wouldn't be visible to the async services either. One registry,
shared by every service regardless of which engine (sync or async) queries
it — the split lives in db/session.py, not here.
"""

from common.db import Base

__all__ = ["Base"]
