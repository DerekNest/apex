"""The WebSocket endpoint browsers connect to for live updates. Auth via
a `token` query param (not a header — browsers can't set custom headers
on the WebSocket handshake), validated with the same JWT decode used
everywhere else."""

from __future__ import annotations

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from dashboard.app.core.security import decode_token
from dashboard.app.ws import manager

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/live")
async def live_updates(websocket: WebSocket, token: str | None = None):
    payload = decode_token(token) if token else None
    if payload is None:
        await websocket.close(code=4401)
        return

    await manager.connect(websocket)
    try:
        while True:
            # The dashboard never sends anything meaningful over this
            # socket — this just blocks until the client disconnects.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)
