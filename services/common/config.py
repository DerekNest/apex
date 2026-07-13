"""Env config shared by every ingestion process. Per-service settings
subclass `BaseIngestionSettings` and add only the fields that service needs,
so e.g. news-ingest doesn't require ALPACA_* vars to be set.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class BaseIngestionSettings(BaseSettings):
    redis_url: str = "redis://localhost:6379/0"
    discord_webhook_url: str | None = None
    log_level: str = "INFO"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
