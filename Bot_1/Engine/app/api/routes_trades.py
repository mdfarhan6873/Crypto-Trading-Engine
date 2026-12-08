"""Direct Delta Exchange coin order history, fills & CSV export (zero stored history DB)."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.api import json_safe
from app.api.auth import require_current_user
from app.core.grid_sync import bot_order_prefix
from app.models.domain import BotDocument, EnvironmentProfile, ProductSpec, UserAccount
from app.utils.decimal_math import ZERO, extract_fill_fee_gst_inr, to_decimal

router = APIRouter(prefix="/api/v1/trades", tags=["trades"])


def parse_timestamp_us(raw: str | int | float | None) -> int | None:
    """Parse ISO-8601 string, seconds epoch, or microsecond epoch into integer microseconds."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val < 10_000_000_000:  # seconds -> microseconds
            return val * 1_000_000
        if val < 10_000_000_000_000:  # milliseconds -> microseconds
            return val * 1_000
        return val
    text = str(raw).strip()
    if text.isdigit():
        return parse_timestamp_us(int(text))
    normalized = text.replace("Z", "+00:00")
    if "T" in normalized and " " in normalized:
        head, tail = normalized.rsplit(" ", 1)
        if ":" in tail and "+" not in tail and "-" not in tail:
            normalized = f"{head}+{tail}"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000)


def normalize_delta_ts(raw: Any) -> str:
    """Convert Delta microsecond int or ISO timestamp into an ISO-8601 UTC string."""
    if raw is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(raw, datetime):
        return raw.isoformat()
    if isinstance(raw, (int, float)):
        sec = float(raw) / (1_000_000.0 if raw > 10_000_000_000 else 1.0)
        return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
    return str(raw)


def normalize_delta_fill(
    f: dict[str, Any],
    env: EnvironmentProfile,
    bot_id: str | None = None,
    product: ProductSpec | None = None,
    inr_rate: Decimal = Decimal("85"),
) -> dict[str, Any]:
    """Normalize a raw Delta Exchange `/v2/fills` row into consistent INR trade JSON."""
    fill_id = str(f.get("id") or f.get("fill_id") or "")
    coid = str(f.get("client_order_id") or (f.get("meta_data") or {}).get("client_order_id") or "")
    prefix = bot_order_prefix(bot_id) if bot_id else ""
    is_bot_order = bool(prefix and coid.startswith(prefix))
    side = str(f.get("side") or "buy").lower()
    price = to_decimal(f.get("price"), ZERO)
    size = max(1, int(Decimal(str(f.get("size") or 1))))
    role = str(f.get("role") or "maker").lower()
    symbol = str(f.get("product_symbol") or f.get("symbol") or (product.symbol if product else ""))
    if "fee_inr" in f:
        fee_inr = to_decimal(f.get("fee_inr"), ZERO)
        gst_inr = to_decimal(f.get("gst_inr"), ZERO)
    else:
        fee_inr, gst_inr = extract_fill_fee_gst_inr(
            f,
            inr_rate=inr_rate,
        )
    meta = f.get("meta_data") or {}
    raw_pnl = meta.get("pnl") if isinstance(meta, dict) else None
    realized_pnl_inr = ZERO
    if raw_pnl is not None:
        settling = str((f.get("settling_asset") or (product.settling_asset if product else "USD"))).upper()
        p_dec = to_decimal(raw_pnl, ZERO)
        realized_pnl_inr = p_dec if settling == "INR" else (p_dec * inr_rate).quantize(Decimal("0.01"))

    return {
        "fill_id": fill_id,
        "bot_id": bot_id or (coid.split("_", 1)[0] if coid else ""),
        "lot_id": None,
        "client_order_id": coid or None,
        "exchange_order_id": str(f.get("order_id") or "") or None,
        "environment": env.value,
        "symbol": symbol,
        "side": side,
        "price_usd": str(price),
        "size": size,
        "role": role,
        "fee_inr": str(fee_inr),
        "gst_inr": str(gst_inr),
        "realized_pnl_inr": str(realized_pnl_inr),
        "is_bot_order": is_bot_order,
        "executed_at": normalize_delta_ts(f.get("created_at") or f.get("ts")),
    }


def normalize_delta_order_history(
    o: dict[str, Any],
    bot_id: str | None = None,
    fallback_symbol: str = "",
) -> dict[str, Any]:
    """Normalize a raw Delta Exchange `/v2/orders/history` row."""
    coid = str(o.get("client_order_id") or "")
    prefix = bot_order_prefix(bot_id) if bot_id else ""
    is_bot_order = bool(prefix and coid.startswith(prefix))
    size = max(0, int(Decimal(str(o.get("size") or 0))))
    unfilled = max(0, int(Decimal(str(o.get("unfilled_size") or 0))))
    return {
        "order_id": str(o.get("id") or ""),
        "client_order_id": coid or None,
        "product_id": o.get("product_id"),
        "symbol": str(o.get("product_symbol") or o.get("symbol") or fallback_symbol),
        "side": str(o.get("side") or "").lower(),
        "order_type": str(o.get("order_type") or "limit_order"),
        "size": size,
        "filled_size": max(0, size - unfilled),
        "unfilled_size": unfilled,
        "limit_price_usd": str(o.get("limit_price")) if o.get("limit_price") is not None else None,
        "avg_fill_price_usd": str(o.get("average_fill_price")) if o.get("average_fill_price") is not None else None,
        "state": str(o.get("state") or "closed").lower(),
        "cancellation_reason": o.get("cancellation_reason"),
        "reduce_only": bool(o.get("reduce_only")),
        "post_only": bool(o.get("post_only")),
        "is_bot_order": is_bot_order,
        "created_at": normalize_delta_ts(o.get("created_at")),
        "updated_at": normalize_delta_ts(o.get("updated_at") or o.get("created_at")),
    }


async def fetch_exchange_history_for_bot(
    orch: Any,
    bot: BotDocument,
    start_time_us: int | None = None,
    end_time_us: int | None = None,
    page_size: int = 100,
) -> dict[str, Any]:
    """Fetch coin-specific Order History + Fills directly from Delta Exchange for a time range."""
    effective_start_us = start_time_us if start_time_us is not None else parse_timestamp_us(bot.created_at.isoformat())
    effective_end_us = end_time_us
    adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
    product = orch.products.get(bot.symbol)

    raw_orders, raw_fills = await asyncio.gather(
        adapter.get_orders_history(
            product_id=bot.product_id,
            page_size=page_size,
            start_time_us=effective_start_us,
            end_time_us=effective_end_us,
        ),
        adapter.get_fills(
            product_id=bot.product_id,
            page_size=page_size,
            start_time_us=effective_start_us,
            end_time_us=effective_end_us,
        ),
    )

    trades = [
        normalize_delta_fill(f, bot.environment, bot_id=bot.bot_id, product=product, inr_rate=bot.inr_conversion_rate)
        for f in raw_fills
    ]
    orders_history = [
        normalize_delta_order_history(o, bot_id=bot.bot_id, fallback_symbol=bot.symbol)
        for o in raw_orders
    ]

    total_fees = sum((to_decimal(t["fee_inr"], ZERO) for t in trades), ZERO)
    total_gst = sum((to_decimal(t["gst_inr"], ZERO) for t in trades), ZERO)
    total_pnl = sum((to_decimal(t["realized_pnl_inr"], ZERO) for t in trades), ZERO)
    buys_count = sum(1 for t in trades if t["side"] == "buy")
    sells_count = sum(1 for t in trades if t["side"] == "sell")
    filled_orders = sum(1 for o in orders_history if o["filled_size"] > 0)
    cancelled_orders = sum(1 for o in orders_history if o["state"] == "cancelled")

    return {
        "source": "delta_exchange_live",
        "symbol": bot.symbol,
        "product_id": bot.product_id,
        "start_time": normalize_delta_ts(effective_start_us) if effective_start_us else None,
        "end_time": normalize_delta_ts(effective_end_us) if effective_end_us else None,
        "trades": trades,
        "orders_history": orders_history,
        "summary": {
            "buys_count": buys_count,
            "sells_count": sells_count,
            "filled_orders_count": filled_orders,
            "cancelled_orders_count": cancelled_orders,
            "total_fees_inr": str(total_fees.quantize(Decimal("0.01"))),
            "total_gst_inr": str(total_gst.quantize(Decimal("0.01"))),
            "realized_pnl_inr": str(total_pnl.quantize(Decimal("0.01"))),
        },
    }


@router.get("/history")
async def get_trade_history(
    request: Request,
    bot_id: str | None = None,
    environment: str | None = None,
    symbol: str | None = None,
    start_ts: str | None = None,
    end_ts: str | None = None,
    limit: int = 100,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    repo = request.app.state.repo
    start_us = parse_timestamp_us(start_ts)
    end_us = parse_timestamp_us(end_ts)

    if bot_id:
        bot = await repo.get_bot(bot_id, user_id=user.user_id)
        if not bot:
            raise HTTPException(status_code=404, detail="Bot not found")
        try:
            hist = await fetch_exchange_history_for_bot(
                orch, bot, start_time_us=start_us, end_time_us=end_us, page_size=min(limit, 200)
            )
            return json_safe(
                {**hist, "pnl_ledger": await repo.list_pnl_entries(bot_id=bot_id, limit=limit, user_id=user.user_id)}
            )
        except Exception as exc:
            return json_safe(
                {
                    "source": "offline_fallback",
                    "error": str(exc),
                    "trades": await repo.list_trades(bot_id=bot_id, limit=limit, user_id=user.user_id),
                    "orders_history": [],
                    "pnl_ledger": await repo.list_pnl_entries(bot_id=bot_id, limit=limit, user_id=user.user_id),
                }
            )

    target_env = EnvironmentProfile(environment) if environment else orch.active_env
    adapter = await orch.get_adapter(target_env, user_id=user.user_id)
    if type(adapter).__name__ == "DeltaRestAdapter" and not (
        getattr(adapter, "api_key", "") and getattr(adapter, "api_secret", "")
    ):
        return json_safe(
            {
                "source": "credentials_required",
                "trades": [],
                "orders_history": [],
                "pnl_ledger": await repo.list_pnl_entries(
                    limit=limit, environment=target_env.value, user_id=user.user_id
                ),
            }
        )
    product = orch.products.get(symbol) if symbol else None
    product_id = product.product_id if product else None
    try:
        raw_orders, raw_fills = await asyncio.gather(
            adapter.get_orders_history(
                product_id=product_id, page_size=min(limit, 100), start_time_us=start_us, end_time_us=end_us
            ),
            adapter.get_fills(
                product_id=product_id, page_size=min(limit, 100), start_time_us=start_us, end_time_us=end_us
            ),
        )
        trades = [
            normalize_delta_fill(f, target_env, product=orch.products.get(str(f.get("product_symbol") or "")) or product)
            for f in raw_fills
        ]
        orders_history = [normalize_delta_order_history(o, fallback_symbol=symbol or "") for o in raw_orders]
        return json_safe(
            {
                "source": "delta_exchange_live",
                "trades": trades,
                "orders_history": orders_history,
                "pnl_ledger": await repo.list_pnl_entries(
                    limit=limit, environment=target_env.value, user_id=user.user_id
                ),
            }
        )
    except Exception as exc:
        return json_safe(
            {
                "source": "offline_fallback",
                "error": str(exc),
                "trades": await repo.list_trades(limit=limit, environment=target_env.value, user_id=user.user_id),
                "orders_history": [],
                "pnl_ledger": await repo.list_pnl_entries(
                    limit=limit, environment=target_env.value, user_id=user.user_id
                ),
            }
        )


@router.get("/export.csv")
async def export_trades_csv(
    request: Request,
    bot_id: str | None = None,
    environment: str | None = None,
    symbol: str | None = None,
    start_ts: str | None = None,
    end_ts: str | None = None,
    user: UserAccount = Depends(require_current_user),
) -> StreamingResponse:
    res = await get_trade_history(
        request=request,
        bot_id=bot_id,
        environment=environment,
        symbol=symbol,
        start_ts=start_ts,
        end_ts=end_ts,
        limit=200,
        user=user,
    )
    trades = res.get("trades") or []

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["fill_id", "bot_id", "environment", "symbol", "side", "price_usd", "size", "role", "fee_inr", "gst_inr", "realized_pnl_inr", "executed_at"]
    )
    for t in trades:
        row = json_safe(t)
        writer.writerow([
            row.get("fill_id", ""),
            row.get("bot_id", ""),
            row.get("environment", ""),
            row.get("symbol", ""),
            row.get("side", ""),
            row.get("price_usd", ""),
            row.get("size", ""),
            row.get("role", ""),
            row.get("fee_inr", ""),
            row.get("gst_inr", ""),
            row.get("realized_pnl_inr", "0.00"),
            row.get("executed_at", ""),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=bot1_delta_trades_inr.csv"},
    )
