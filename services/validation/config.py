from __future__ import annotations

from common.config import BaseIngestionSettings


class ValidationSettings(BaseIngestionSettings):
    # Docker-network default (matches dashboard-backend's compose
    # environment) — override via env var for a non-Docker run.
    database_url: str = "postgresql+asyncpg://apex:apex_dev@db:5432/apex"

    demotion_threshold: int = 3
    promotion_threshold: int = 5
    heartbeat_interval_s: float = 60.0
