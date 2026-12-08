"""Per-user HMAC session tokens, legacy Bearer token compatibility, and FastAPI/WS auth guards."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import Depends, HTTPException, Request, WebSocket

from app.config import settings
from app.models.domain import DEFAULT_ADMIN_USER_ID, UserAccount


def extract_request_token(request: Request) -> str:
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    alt_hdr = (request.headers.get("x-engine-token") or "").strip()
    if alt_hdr:
        return alt_hdr
    return (request.query_params.get("token") or "").strip()


def extract_ws_token(websocket: WebSocket) -> str:
    token = (websocket.query_params.get("token") or "").strip()
    if token:
        return token
    auth_hdr = (websocket.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return ""


def is_token_valid(candidate: str, app: Any | None = None) -> bool:
    """Validate a candidate token synchronously when app vault is optional (back-compat for /health & unit tests)."""
    cleaned = (candidate or "").strip()
    expected = settings.get_dashboard_auth_token()
    if cleaned and expected and hmac.compare_digest(cleaned.encode("utf-8"), expected.encode("utf-8")):
        return True
    if cleaned and cleaned.startswith("b1u.") and app is not None:
        orch = getattr(getattr(app, "state", None), "orchestrator", None)
        if orch is not None and orch.vault.verify_session_token(cleaned) is not None:
            return True
    if not cleaned:
        if settings.is_multi_user_configured():
            return False
        return True
    return False


async def _resolve_admin_account(orch: Any | None) -> UserAccount:
    admin_email, _, admin_name = settings.get_initial_admin_config()
    if orch is not None:
        saved = await orch.repo.get_user(DEFAULT_ADMIN_USER_ID)
        if saved is not None:
            return saved
    return UserAccount(
        user_id=DEFAULT_ADMIN_USER_ID,
        email=admin_email,
        display_name=admin_name,
        password_hash="",
        role="admin",
    )


async def resolve_user_from_token(app: Any, token: str) -> UserAccount | None:
    """Resolve `UserAccount` from a signed `b1u.` user session token or legacy `DASHBOARD_AUTH_TOKEN`."""
    orch = getattr(getattr(app, "state", None), "orchestrator", None) if app is not None else None
    cleaned = (token or "").strip()

    if cleaned:
        if cleaned.startswith("b1u.") and orch is not None:
            claims = orch.vault.verify_session_token(cleaned)
            if claims and isinstance(claims.get("uid"), str):
                user = await orch.repo.get_user(str(claims["uid"]))
                if user is not None and not user.disabled:
                    return user
            return None

        expected = settings.get_dashboard_auth_token()
        if expected and hmac.compare_digest(cleaned.encode("utf-8"), expected.encode("utf-8")):
            admin = await _resolve_admin_account(orch)
            return None if admin.disabled else admin
        return None

    # Allow unauthenticated local single-user access ONLY when no auth tokens/invite/users exist.
    if settings.is_multi_user_configured():
        return None
    if orch is not None:
        if await orch.repo.count_users() > 0:
            return None
        invite_setting = await orch.repo.get_app_setting("invite_code")
        if invite_setting:
            return None
    return await _resolve_admin_account(orch)


async def require_current_user(request: Request) -> UserAccount:
    """FastAPI dependency returning the authenticated user (401 when missing/invalid/disabled)."""
    token = extract_request_token(request)
    user = await resolve_user_from_token(request.app, token)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required: sign in or provide a valid Bearer session token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_admin_user(user: UserAccount = Depends(require_current_user)) -> UserAccount:
    """FastAPI dependency enforcing administrator privileges."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator permission required.")
    return user


async def require_api_auth(request: Request) -> None:
    """Back-compatible Bearer guard delegating to per-user authentication."""
    await require_current_user(request)


async def resolve_ws_user(websocket: WebSocket) -> UserAccount | None:
    """Authenticate an incoming WebSocket connection to its exact `UserAccount`."""
    token = extract_ws_token(websocket)
    return await resolve_user_from_token(websocket.app, token)


def is_ws_authorized(websocket: WebSocket) -> bool:
    """Synchronous legacy check for simple Bearer WS tests."""
    expected = settings.get_dashboard_auth_token()
    token = extract_ws_token(websocket)
    if token.startswith("b1u."):
        orch = getattr(getattr(websocket.app, "state", None), "orchestrator", None)
        return bool(orch is not None and orch.vault.verify_session_token(token) is not None)
    if not expected:
        return not settings.is_multi_user_configured()
    if not token:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
