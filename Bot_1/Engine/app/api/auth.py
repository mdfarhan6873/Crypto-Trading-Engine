"""Optional Bearer-token authentication guard for remote Dashboard (Netlify) deployments."""

from __future__ import annotations

import hmac
from fastapi import HTTPException, Request, WebSocket

from app.config import settings


def extract_request_token(request: Request) -> str:
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    alt_hdr = (request.headers.get("x-engine-token") or "").strip()
    if alt_hdr:
        return alt_hdr
    return (request.query_params.get("token") or "").strip()


def is_token_valid(candidate: str) -> bool:
    expected = settings.get_dashboard_auth_token()
    if not expected:
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


async def require_api_auth(request: Request) -> None:
    """Enforce DASHBOARD_AUTH_TOKEN when configured (no-op when unset for local dev/tests)."""
    expected = settings.get_dashboard_auth_token()
    if not expected:
        return
    token = extract_request_token(request)
    if not token or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="Engine access locked: invalid or missing Bearer access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def is_ws_authorized(websocket: WebSocket) -> bool:
    expected = settings.get_dashboard_auth_token()
    if not expected:
        return True
    token = (websocket.query_params.get("token") or "").strip()
    if not token:
        auth_hdr = (websocket.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
    if not token:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
