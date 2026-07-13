"""Dashboard settings — ported from Wissehr's backend/app/core/config.py.
Storage/S3 settings dropped (no file storage — Wissehr's PDFs/signatures
have no APEX equivalent); `REDIS_URL` added (the WebSocket bridge, task
32, subscribes to the same bus every other service uses).

`DATABASE_URL` here is a psycopg2-style URL (`postgresql://...`), not the
`postgresql+asyncpg://...` URL Validation/Risk & Execution use — this is
the one place in the codebase using a *sync* SQLAlchemy engine, matching
Wissehr's FastAPI-request-scoped session pattern directly, rather than the
async pattern the rest of this codebase uses (see db/session.py's
docstring for why).
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "postgresql://apex:apex_dev@localhost:55432/apex"
    redis_url: str = "redis://localhost:6379/0"

    secret_key: str = "change_this_to_a_random_secret_in_production_min_32_chars"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 480
    refresh_token_expire_days: int = 30

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
