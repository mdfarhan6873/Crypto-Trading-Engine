"""Real-time WebSocket stream pushing per-user live ticks, lot lines, and health events to Next.js UI."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.api.auth import resolve_ws_user

router = APIRouter(tags=["stream"])


@router.websocket("/api/v1/stream")
async def stream_updates(websocket: WebSocket) -> None:
    user = await resolve_ws_user(websocket)
    if user is None:
        await websocket.close(code=1008, reason="Unauthorized")
        return
    await websocket.accept()
    orch = websocket.app.state.orchestrator
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)
    orch.ui_subscribers.add(queue)
    orch.ui_subscriber_users[queue] = user.user_id
    try:
        while True:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                await websocket.send_json(msg)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "health_heartbeat", "data": {"leader_lock": orch.has_leader_lock}})
    except WebSocketDisconnect:
        pass
    finally:
        orch.ui_subscribers.discard(queue)
        orch.ui_subscriber_users.pop(queue, None)
