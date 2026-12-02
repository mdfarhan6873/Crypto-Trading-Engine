"""System Health & Live Raw JSON Inspector API endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request

from app.api import json_safe
from app.api.auth import extract_request_token, is_token_valid, require_api_auth
from app.config import settings
from app.models.domain import EnvironmentProfile

router = APIRouter(prefix="/api/v1", tags=["system"])


@router.get("/account/overview", dependencies=[Depends(require_api_auth)])
async def get_account_overview(
    request: Request,
    environment: EnvironmentProfile | None = None,
    refresh: bool = False,
) -> dict:
    """Return full wallet INR/USD balance and ALL open coin positions from Delta Exchange."""
    orch = request.app.state.orchestrator
    overview = await orch.get_account_overview(env=environment, force=refresh)
    return json_safe(overview)


@router.get("/health")
async def get_health(request: Request) -> dict:
    orch = request.app.state.orchestrator
    redis = request.app.state.redis
    redis_status = await redis.ping_diagnostics()
    auth_required = bool(settings.get_dashboard_auth_token())
    unlocked = is_token_valid(extract_request_token(request))
    if auth_required and not unlocked:
        return json_safe(
            {
                "status": "ok" if redis_status.get("connected") else "degraded",
                "auth_required": True,
                "locked": True,
            }
        )
    ws_mgr = orch.ws_managers.get(orch.active_env)
    rest_adapter = orch.rest_adapters.get(orch.active_env)
    ws_snap = ws_mgr.health_snapshot() if ws_mgr else {"public_connected": False, "private_connected": False}
    return json_safe(
        {
            "status": "ok" if redis_status.get("connected") else "degraded",
            "auth_required": auth_required,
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


@router.get("/system/diagnostics", dependencies=[Depends(require_api_auth)])
async def get_system_diagnostics(request: Request) -> dict:
    """Comprehensive live JSON payload for the Dashboard's System Health & JSON Inspector."""
    orch = request.app.state.orchestrator
    redis = request.app.state.redis
    repo = request.app.state.repo

    redis_status = await redis.ping_diagnostics()
    bots = await repo.list_bots()
    events = await repo.list_events(limit=50)
    ws_mgr = orch.ws_managers.get(orch.active_env)
    rest_adapter = orch.rest_adapters.get(orch.active_env)

    return json_safe(
        {
            "captured_at": datetime.now(timezone.utc),
            "engine": {
                "instance_id": redis.instance_id,
                "active_environment": orch.active_env.value,
                "has_leader_lock": orch.has_leader_lock,
                "uptime_seconds": int((datetime.now(timezone.utc) - orch.started_at).total_seconds()),
                "active_ws_subscribers": len(orch.ui_subscribers),
            },
            "redis": redis_status,
            "delta_exchange": {
                "endpoints": {
                    k: v
                    for k, v in settings.endpoints_for(orch.active_env).items()
                    if "secret" not in k and "key" not in k
                },
                "ws_health": ws_mgr.health_snapshot() if ws_mgr else None,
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


@router.get("/system/audit-logs", dependencies=[Depends(require_api_auth)])
async def get_audit_logs(request: Request) -> dict:
    """Return last 50 sanitized Delta REST & WS request-response JSON entries."""
    orch = request.app.state.orchestrator
    return json_safe({"items": orch.audit_buffer.list_items()})
