"""Multi-user authentication, invite-code registration, session inspection, and admin invite controls."""

from __future__ import annotations

import hmac
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.auth import require_admin_user, require_current_user
from app.config import settings
from app.models.domain import DEFAULT_ADMIN_USER_ID, UserAccount
from app.utils.crypto import SecretVault, hash_password, verify_password

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=160)
    password: str = Field(..., min_length=6, max_length=128)
    display_name: str = Field(default="", max_length=60)
    invite_code: str = Field(..., min_length=1, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(default="", max_length=160)
    password: str = Field(..., min_length=1, max_length=128)


class UpdateInviteCodeRequest(BaseModel):
    invite_code: str = Field(..., min_length=4, max_length=64)


class UpdateUserStatusRequest(BaseModel):
    disabled: bool


def _public_user(user: UserAccount) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "email": user.email,
        "display_name": user.display_name or user.email.split("@", 1)[0],
        "role": user.role,
        "disabled": bool(user.disabled),
        "created_at": user.created_at.isoformat(),
    }


async def _effective_invite_code(orch: Any) -> tuple[str, str]:
    redis_code = ((await orch.repo.get_app_setting("invite_code")) or "").strip()
    if redis_code:
        return redis_code, "admin"
    env_code = settings.get_registration_invite_code().strip()
    if env_code:
        return env_code, "env"
    return "", "unset"


async def _user_has_credentials(orch: Any, user_id: str) -> bool:
    api_key, api_secret, _ = await orch._resolve_live_credentials(user_id=user_id)
    return bool(api_key and api_secret)


@router.post("/register")
async def register_user(body: RegisterRequest, request: Request) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    configured_invite, _ = await _effective_invite_code(orch)
    if not configured_invite:
        raise HTTPException(
            status_code=403,
            detail="New account registration is disabled until an invite code is configured by Admin.",
        )

    candidate_invite = body.invite_code.strip()
    if not candidate_invite or not hmac.compare_digest(
        candidate_invite.encode("utf-8"), configured_invite.encode("utf-8")
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid invite code. Contact the administrator for a valid invite code.",
        )

    email_norm = body.email.strip().lower()
    if "@" not in email_norm or "." not in email_norm.split("@", 1)[-1] or " " in email_norm:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")

    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    if await orch.repo.get_user_by_email(email_norm) is not None:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    admin_email, _, _ = settings.get_initial_admin_config()
    if email_norm == admin_email.strip().lower():
        raise HTTPException(status_code=409, detail="This email is reserved for the administrator account.")

    display_name = body.display_name.strip() or email_norm.split("@", 1)[0][:40]
    new_user = UserAccount(
        user_id=f"usr_{uuid4().hex[:12]}",
        email=email_norm,
        display_name=display_name,
        password_hash=hash_password(body.password),
        role="user",
    )
    await orch.repo.save_user(new_user)

    token = orch.vault.create_session_token(
        new_user.user_id,
        new_user.role,
        ttl_hours=settings.auth_token_ttl_hours,
    )
    has_creds = await _user_has_credentials(orch, new_user.user_id)
    return {
        "status": "ok",
        "token": token,
        "user": _public_user(new_user),
        "has_credentials": has_creds,
    }


@router.post("/login")
async def login_user(body: LoginRequest, request: Request) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    email_norm = body.email.strip().lower()
    password = body.password

    user: UserAccount | None = None
    if email_norm:
        user = await orch.repo.get_user_by_email(email_norm)

    authenticated = False
    if user is not None:
        if user.disabled:
            raise HTTPException(status_code=403, detail="This account has been disabled by the administrator.")
        if user.password_hash and verify_password(password, user.password_hash):
            authenticated = True
        elif user.user_id == DEFAULT_ADMIN_USER_ID:
            dash_tok = settings.get_dashboard_auth_token()
            if dash_tok and hmac.compare_digest(password.encode("utf-8"), dash_tok.encode("utf-8")):
                authenticated = True
    else:
        # Allow legacy Admin token login if operator signs in with DASHBOARD_AUTH_TOKEN directly
        dash_tok = settings.get_dashboard_auth_token()
        admin_email, admin_pw, admin_name = settings.get_initial_admin_config()
        if (not email_norm or email_norm == admin_email.strip().lower()) and dash_tok:
            if hmac.compare_digest(password.encode("utf-8"), dash_tok.encode("utf-8")):
                user = await orch.repo.get_user(DEFAULT_ADMIN_USER_ID) or UserAccount(
                    user_id=DEFAULT_ADMIN_USER_ID,
                    email=admin_email,
                    display_name=admin_name,
                    password_hash="",
                    role="admin",
                )
                authenticated = True
        elif email_norm == admin_email.strip().lower() and admin_pw:
            if hmac.compare_digest(password.encode("utf-8"), admin_pw.encode("utf-8")):
                user = await orch.repo.get_user(DEFAULT_ADMIN_USER_ID) or UserAccount(
                    user_id=DEFAULT_ADMIN_USER_ID,
                    email=admin_email,
                    display_name=admin_name,
                    password_hash="",
                    role="admin",
                )
                authenticated = True

    if not authenticated or user is None:
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token = orch.vault.create_session_token(
        user.user_id,
        user.role,
        ttl_hours=settings.auth_token_ttl_hours,
    )
    has_creds = await _user_has_credentials(orch, user.user_id)
    return {
        "status": "ok",
        "token": token,
        "user": _public_user(user),
        "has_credentials": has_creds,
    }


@router.get("/me")
async def get_current_session(
    request: Request,
    user: UserAccount = Depends(require_current_user),
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    has_creds = await _user_has_credentials(orch, user.user_id)
    invite_code, _ = await _effective_invite_code(orch)
    user_bots = await orch.repo.list_bots(environment=orch.active_env.value, user_id=user.user_id)
    return {
        "user": _public_user(user),
        "has_credentials": has_creds,
        "invite_configured": bool(invite_code),
        "bots_count": len(user_bots),
    }


@router.get("/admin/invite-code")
async def get_admin_invite_code(
    request: Request,
    _admin: UserAccount = Depends(require_admin_user),
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    code, source = await _effective_invite_code(orch)
    return {
        "configured": bool(code),
        "invite_code": code,
        "masked": SecretVault.mask_secret(code) if code else "",
        "source": source,
    }


@router.put("/admin/invite-code")
async def update_admin_invite_code(
    body: UpdateInviteCodeRequest,
    request: Request,
    _admin: UserAccount = Depends(require_admin_user),
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    cleaned = body.invite_code.strip()
    if len(cleaned) < 4 or " " in cleaned:
        raise HTTPException(
            status_code=400,
            detail="Invite code must be 4-64 characters with no spaces.",
        )
    await orch.repo.set_app_setting("invite_code", cleaned)
    return {
        "status": "ok",
        "configured": True,
        "invite_code": cleaned,
        "masked": SecretVault.mask_secret(cleaned),
        "source": "admin",
    }


@router.get("/admin/users")
async def list_admin_users(
    request: Request,
    _admin: UserAccount = Depends(require_admin_user),
) -> dict[str, Any]:
    orch = request.app.state.orchestrator
    users = await orch.repo.list_users()
    rows: list[dict[str, Any]] = []
    for u in users:
        has_creds = await _user_has_credentials(orch, u.user_id)
        bots = await orch.repo.list_bots(environment=orch.active_env.value, user_id=u.user_id)
        rows.append(
            {
                **_public_user(u),
                "has_credentials": has_creds,
                "bots_count": len(bots),
            }
        )
    return {"users": rows, "count": len(rows)}


@router.put("/admin/users/{target_user_id}/status")
async def update_user_status(
    target_user_id: str,
    body: UpdateUserStatusRequest,
    request: Request,
    _admin: UserAccount = Depends(require_admin_user),
) -> dict[str, Any]:
    if target_user_id == DEFAULT_ADMIN_USER_ID:
        raise HTTPException(status_code=400, detail="Cannot disable the primary administrator account.")
    orch = request.app.state.orchestrator
    target = await orch.repo.get_user(target_user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found.")
    updated = target.model_copy(update={"disabled": body.disabled})
    await orch.repo.save_user(updated)
    return {"status": "ok", "user": _public_user(updated)}
