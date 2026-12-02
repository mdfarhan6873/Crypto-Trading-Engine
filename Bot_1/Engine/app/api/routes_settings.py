"""Exchange credentials, environment switching, and Delta connection diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.api import json_safe
from app.api.auth import require_api_auth
from app.config import settings
from app.models.domain import EnvironmentProfile

router = APIRouter(prefix="/api/v1/settings", tags=["settings"], dependencies=[Depends(require_api_auth)])


class CredentialsUpdateRequest(BaseModel):
    environment: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET
    api_key: str = ""
    api_secret: str = ""
    set_active: bool = True


@router.get("/credentials")
async def get_credentials_status(request: Request) -> dict:
    orch = request.app.state.orchestrator
    profiles = []
    for env in (EnvironmentProfile.INDIA_MAINNET,):
        ep = settings.endpoints_for("INDIA_MAINNET")
        env_has_key = bool(ep["api_key"] and ep["api_secret"])
        stored = None if env_has_key else await orch.repo.get_credentials(env)
        has_key = env_has_key or bool(stored and stored.get("api_key_encrypted"))
        masked = (
            f"{orch.vault.mask_secret(ep['api_key'])} (.env)"
            if env_has_key
            else (stored.get("api_key_masked", "") if stored else "")
        )
        profiles.append(
            {
                "environment": env.value,
                "label": "Delta Exchange India LIVE",
                "source": "env" if env_has_key else ("redis" if stored else "none"),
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
async def update_credentials(request: Request, payload: CredentialsUpdateRequest) -> dict:
    orch = request.app.state.orchestrator
    if payload.api_key and payload.api_secret:
        settings.save_live_credentials_to_env(payload.api_key, payload.api_secret)
        doc = {
            "environment_id": payload.environment.value,
            "api_key_masked": orch.vault.mask_secret(payload.api_key),
            "api_key_encrypted": orch.vault.encrypt(payload.api_key),
            "api_secret_encrypted": orch.vault.encrypt(payload.api_secret),
            "updated_at": datetime.now(timezone.utc),
        }
        await orch.repo.save_credentials(payload.environment, doc)
        # Reset cached adapter so next call picks up fresh .env keys
        if payload.environment in orch.rest_adapters:
            await orch.rest_adapters[payload.environment].close()
            del orch.rest_adapters[payload.environment]

    if payload.set_active:
        orch.active_env = payload.environment

    orch.invalidate_wallet_cache(payload.environment)
    try:
        if payload.api_key and payload.api_secret:
            await orch.restart_ws(payload.environment)
        elif payload.set_active:
            await orch._ensure_ws_started(payload.environment)
    except Exception:
        pass

    return json_safe({"status": "updated", "active_environment": orch.active_env.value})


@router.post("/test-connection")
async def test_exchange_connection(request: Request, environment: EnvironmentProfile | None = None) -> dict:
    orch = request.app.state.orchestrator
    target_env = environment or orch.active_env
    adapter = await orch.get_adapter(target_env)
    try:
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
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Connection test failed for {target_env.value}: {exc}") from exc
