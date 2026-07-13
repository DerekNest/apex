from __future__ import annotations

from common.config import BaseIngestionSettings


class SignalServiceSettings(BaseIngestionSettings):
    # Docker-network default (matches dashboard-backend's compose
    # environment) — override via env var for a non-Docker run, same
    # convention as every other settings class in this codebase.
    database_url: str = "postgresql+asyncpg://apex:apex_dev@db:5432/apex"

    dispatch_timeout_s: float = 5.0
    error_budget_threshold: int = 5
    regime_publish_interval_s: float = 5.0
