"""Dashboard FastAPI entry — ported from Wissehr's backend/main.py
structure (CORS, `Base.metadata.create_all` at import time, router
registration under `/api`, `/health`). No file-storage proxy endpoint
(Wissehr's `/api/files/{key:path}` — no APEX equivalent, nothing here
stores PDFs/signatures)."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from dashboard.app.api.routes import auth, positions, risk, signals, strategies, ws
from dashboard.app.core.config import settings
from dashboard.app.db.base import Base
from dashboard.app.db.session import engine
from dashboard.app.ws import LiveBridge

Base.metadata.create_all(bind=engine)

bridge = LiveBridge(redis_url=settings.redis_url)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await bridge.start()
    yield
    await bridge.stop()


app = FastAPI(title="APEX Dashboard API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten per-env in production, matching Wissehr's own noted caveat
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api")
app.include_router(positions.router, prefix="/api")
app.include_router(strategies.router, prefix="/api")
app.include_router(risk.router, prefix="/api")
app.include_router(signals.router, prefix="/api")
app.include_router(ws.router)


@app.get("/health")
def health():
    return {"status": "ok"}
