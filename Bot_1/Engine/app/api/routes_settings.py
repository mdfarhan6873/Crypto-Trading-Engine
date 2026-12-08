"""Per-user exchange credentials, environment switching, and Delta connection diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel

from app.adapters.delta_rest import DeltaRestAdapter
from app.api import json_safe
from app.api.auth import require_current_user
from app.config import settings
from app.models.domain import DEFAULT_ADMIN_USER_ID, EnvironmentProfile, UserAccount

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])


class CredentialsUpdateRequest(BaseModel):
    environment: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET
    api_key: str = ""
    api_secret: str = ""
    set_active: bool = True


class CredentialsTestRequest(BaseModel):
    environment: EnvironmentProfile | None = None
    api_key: str = ""
    api_secret: str = ""


@router.get("/credentials")
async def get_credentials_status(
    request: Request,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    profiles = []
    for env in (EnvironmentProfile.INDIA_MAINNET,):
        ep = settings.endpoints_for("INDIA_MAINNET")
        is_admin = user.user_id == DEFAULT_ADMIN_USER_ID
        env_has_key = bool(is_admin and ep["api_key"] and ep["api_secret"])
        stored = None if env_has_key else await orch.repo.get_credentials(env, user_id=user.user_id)
        has_key = env_has_key or bool(stored and stored.get("api_key_encrypted") and stored.get("api_secret_encrypted"))
        masked = (
            f"{orch.vault.mask_secret(ep['api_key'])} (.env)"
            if env_has_key
            else (stored.get("api_key_masked", "") if stored else "")
        )
        profiles.append(
            {
                "environment": env.value,
                "label": "Delta Exchange India LIVE",
                "source": "env" if env_has_key else ("redis" if has_key else "none"),
                "rest_url": ep["rest_url"],
                "ws_public_url": ep["ws_public_url"],
                "ws_private_url": ep["ws_private_url"],
                "has_credentials": has_key,
                "api_key_masked": masked,
                "is_active": orch.active_env == env,
            }
        )
    return json_safe({"active_environment": orch.active_env.value, "profiles": profiles})


@router.put("/credentials")
async def update_credentials(
    request: Request,
    payload: CredentialsUpdateRequest,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    api_key = payload.api_key.strip()
    api_secret = payload.api_secret.strip()
    if (api_key and not api_secret) or (api_secret and not api_key):
        raise HTTPException(status_code=400, detail="Provide both Delta Exchange API Key and API Secret.")

    if api_key and api_secret:
        if user.user_id == DEFAULT_ADMIN_USER_ID:
            settings.save_live_credentials_to_env(api_key, api_secret)
        doc = {
            "environment_id": payload.environment.value,
            "api_key_masked": orch.vault.mask_secret(api_key),
            "api_key_encrypted": orch.vault.encrypt(api_key),
            "api_secret_encrypted": orch.vault.encrypt(api_secret),
            "updated_at": datetime.now(timezone.utc),
        }
        await orch.repo.save_credentials(payload.environment, doc, user_id=user.user_id)

        old_user_adapter = orch.user_rest_adapters.pop(user.user_id, None)
        if old_user_adapter is not None:
            try:
                await old_user_adapter.close()
            except Exception:
                pass
        if user.user_id == DEFAULT_ADMIN_USER_ID and payload.environment in orch.rest_adapters:
            try:
                await orch.rest_adapters[payload.environment].close()
            except Exception:
                pass
            del orch.rest_adapters[payload.environment]

    if payload.set_active and user.user_id == DEFAULT_ADMIN_USER_ID:
        orch.active_env = payload.environment

    orch.invalidate_wallet_cache(payload.environment, user_id=user.user_id)
    try:
        if api_key and api_secret:
            await orch.restart_ws(payload.environment, user_id=user.user_id)
        elif payload.set_active:
            await orch._ensure_ws_started(payload.environment, user_id=user.user_id)
    except Exception:
        pass

    return json_safe({"status": "updated", "active_environment": orch.active_env.value})


@router.post("/test-connection")
async def test_exchange_connection(
    request: Request,
    environment: EnvironmentProfile | None = None,
    payload: CredentialsTestRequest | None = Body(default=None),
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    target_env = (payload.environment if payload and payload.environment else None) or environment or orch.active_env

    temp_adapter: DeltaRestAdapter | None = None
    try:
        if payload and payload.api_key.strip() and payload.api_secret.strip():
            ep = settings.endpoints_for(target_env)
            temp_adapter = DeltaRestAdapter(
                rest_url=ep["rest_url"],
                cdn_url=ep["cdn_url"],
                api_key=payload.api_key.strip(),
                api_secret=payload.api_secret.strip(),
                audit_buffer=orch.audit_buffer,
            )
            adapter = temp_adapter
        else:
            adapter = await orch.get_adapter(target_env, user_id=user.user_id)
            if isinstance(adapter, DeltaRestAdapter) and not (adapter.api_key and adapter.api_secret):
                raise HTTPException(
                    status_code=400,
                    detail="No Delta Exchange API credentials configured for this account yet.",
                )

        profile = await adapter.get_profile()
        avail_inr, total_inr = await adapter.get_wallet_balance_inr()
        return json_safe(
            {
                "connected": True,
                "environment": target_env.value,
                "profile": profile,
                "available_inr": avail_inr,
                "total_inr": total_inr,
            }
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Connection test failed for {target_env.value}: {exc}") from exc
    finally:
        if temp_adapter is not None:
            try:
                await temp_adapter.close()
            except Exception:
                pass
