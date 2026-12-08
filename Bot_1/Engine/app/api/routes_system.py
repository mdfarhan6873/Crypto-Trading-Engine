"""System Health, Per-User Account Overview, and Live Raw JSON Inspector API endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request

from app.api import json_safe
from app.api.auth import (
    extract_request_token,
    require_admin_user,
    require_current_user,
    resolve_user_from_token,
)
from app.config import settings
from app.models.domain import DEFAULT_ADMIN_USER_ID, EnvironmentProfile, UserAccount

router = APIRouter(prefix="/api/v1", tags=["system"])


def _merged_ws_health(orch, user_id: str) -> dict:
    shared_ws = orch.ws_managers.get(orch.active_env)
    user_ws = orch.user_ws_managers.get(user_id)
    shared_snap = shared_ws.health_snapshot() if shared_ws else {"public_connected": False, "private_connected": False}
    if user_ws is None or user_ws is shared_ws:
        return shared_snap
    user_snap = user_ws.health_snapshot()
    return {
        **shared_snap,
        "private_connected": user_snap.get("private_connected", False),
        "private_authenticated": user_snap.get("private_authenticated", False),
        "private_messages": user_snap.get("private_messages", 0),
        "private_error": user_snap.get("private_error"),
    }


@router.get("/account/overview")
async def get_account_overview(
    request: Request,
    environment: EnvironmentProfile | None = None,
    refresh: bool = False,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Return full wallet INR/USD balance and ALL open coin positions for this logged-in account."""
    orch = request.app.state.orchestrator
    overview = await orch.get_account_overview(env=environment, force=refresh, user_id=user.user_id)
    return json_safe(overview)


@router.get("/health")
async def get_health(request: Request) -> dict:
    orch = request.app.state.orchestrator
    redis = request.app.state.redis
    redis_status = await redis.ping_diagnostics()

    invite_in_redis = (await orch.repo.get_app_setting("invite_code")) or ""
    invite_required = bool(invite_in_redis or settings.get_registration_invite_code())
    users_count = await orch.repo.count_users()
    auth_required = bool(settings.is_multi_user_configured() or users_count > 0 or invite_in_redis)

    token = extract_request_token(request)
    user = await resolve_user_from_token(request.app, token)
    if auth_required and user is None:
        return json_safe(
            {
                "status": "ok" if redis_status.get("connected") else "degraded",
                "auth_required": True,
                "auth_mode": "multi_user",
                "invite_required": invite_required,
                "has_users": users_count > 0,
                "locked": True,
            }
        )

    uid = user.user_id if user is not None else DEFAULT_ADMIN_USER_ID
    ws_snap = _merged_ws_health(orch, uid)
    rest_adapter = orch.user_rest_adapters.get(uid) or orch.rest_adapters.get(orch.active_env)
    return json_safe(
        {
            "status": "ok" if redis_status.get("connected") else "degraded",
            "auth_required": auth_required,
            "auth_mode": "multi_user",
            "invite_required": invite_required,
            "has_users": users_count > 0,
            "locked": False,
            "environment": orch.active_env.value,
            "leader_lock": orch.has_leader_lock,
            "instance_id": redis.instance_id,
            "uptime_seconds": int((datetime.now(timezone.utc) - orch.started_at).total_seconds()),
            "redis": redis_status,
            "delta_ws": ws_snap,
            "rate_limit_remaining": rest_adapter.rate_limit_remaining if rest_adapter else None,
            "rate_limit_reset": rest_adapter.rate_limit_reset if rest_adapter else None,
            "clock_offset_sec": rest_adapter.server_time_offset_sec if rest_adapter else 0,
            "inr_conversion_rate": "85",
        }
    )


@router.get("/system/diagnostics")
async def get_system_diagnostics(
    request: Request,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Comprehensive per-user live JSON payload for the Dashboard's System Health & JSON Inspector."""
    orch = request.app.state.orchestrator
    redis = request.app.state.redis
    repo = request.app.state.repo

    redis_status = await redis.ping_diagnostics()
    bots = await repo.list_bots(user_id=user.user_id)
    events = await repo.list_events(limit=80)
    if user.role != "admin":
        events = [e for e in events if e.user_id == user.user_id]
    events = events[:50]

    ws_snap = _merged_ws_health(orch, user.user_id)
    rest_adapter = orch.user_rest_adapters.get(user.user_id) or (
        orch.rest_adapters.get(orch.active_env) if user.user_id == DEFAULT_ADMIN_USER_ID else None
    )
    user_ws_subscribers = sum(1 for uid in orch.ui_subscriber_users.values() if uid == user.user_id)

    return json_safe(
        {
            "captured_at": datetime.now(timezone.utc),
            "engine": {
                "instance_id": redis.instance_id,
                "active_environment": orch.active_env.value,
                "has_leader_lock": orch.has_leader_lock,
                "uptime_seconds": int((datetime.now(timezone.utc) - orch.started_at).total_seconds()),
                "active_ws_subscribers": user_ws_subscribers,
            },
            "redis": redis_status,
            "delta_exchange": {
                "endpoints": {
                    k: v
                    for k, v in settings.endpoints_for(orch.active_env).items()
                    if "secret" not in k and "key" not in k
                },
                "ws_health": ws_snap,
                "rate_limit_remaining": rest_adapter.rate_limit_remaining if rest_adapter else None,
                "rate_limit_reset": rest_adapter.rate_limit_reset if rest_adapter else None,
            },
            "live_quotes": orch.quotes,
            "live_orderbooks": {
                sym: {
                    "top_bid": book.bids[0].model_dump() if book.bids else None,
                    "top_ask": book.asks[0].model_dump() if book.asks else None,
                    "top_3_bid_depth": book.top_bid_depth,
                    "top_3_ask_depth": book.top_ask_depth,
                    "ts": book.ts,
                }
                for sym, book in orch.orderbooks.items()
            },
            "bots_summary": [
                {
                    "bot_id": b.bot_id,
                    "symbol": b.symbol,
                    "status": b.status,
                    "center_point_usd": b.center_point_usd,
                    "next_buy_price_usd": b.next_buy_price_usd,
                    "next_sell_price_usd": b.next_sell_price_usd,
                    "max_buy_price_usd": b.max_buy_price_usd,
                    "net_contracts": b.exchange_net_position.net_contracts,
                    "last_safeguard_reason": b.last_safeguard_reason,
                    "last_reconciled_at": b.last_reconciled_at,
                }
                for b in bots
            ],
            "recent_system_events": events,
        }
    )


@router.get("/system/audit-logs")
async def get_audit_logs(
    request: Request,
    _admin: UserAccount = Depends(require_admin_user),
) -> dict:
    """Return last 50 sanitized Delta REST & WS request-response JSON entries (admin only)."""
    orch = request.app.state.orchestrator
    return json_safe({"items": orch.audit_buffer.list_items()})
