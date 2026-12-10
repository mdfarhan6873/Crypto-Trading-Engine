"""Bot CRUD, Dip-to-Exhaustion Simulator, Backtester & Lifecycle Controls."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api import json_safe
from app.api.auth import require_current_user
from app.api.routes_trades import fetch_exchange_history_for_bot, parse_timestamp_us
from app.core.backtest_runner import run_backtest
from app.core.center_engine import (
    apply_sell_fill,
    compute_next_buy_price,
    compute_next_sell_price,
    recompute_exchange_position_summary,
    sync_primary_order_fields,
)
from app.core.dip_simulator import simulate_dip_ladder
from app.core.grid_sync import (
    _cancel_orders_parallel,
    build_client_order_id,
    cancel_all_grid_orders,
    clear_crossing_guard,
    sync_sliding_grid_with_exchange,
)
from app.core.reconciler import (
    acknowledge_contract_size_change,
    bot_order_prefix,
    ensure_bot_contract_size_safe,
    fetch_live_products,
    fetch_live_ticker,
    reconcile_bot_with_exchange,
)
from app.models.domain import (
    DEFAULT_ADMIN_USER_ID,
    BotDocument,
    BotStatus,
    EnvironmentProfile,
    ExecutionPoint,
    MarketQuote,
    ProductSpec,
    StrategyConfig,
    SystemEvent,
    UserAccount,
)
from app.utils.decimal_math import ZERO, effective_market_price, to_decimal

router = APIRouter(prefix="/api/v1/bots", tags=["bots"])


class SimulateLadderRequest(BaseModel):
    symbol: str = "BTCUSD"
    start_price_usd: str
    wallet_inr: str = "250000"
    max_buy_price_usd: str | None = None
    strategy_config: StrategyConfig = Field(default_factory=StrategyConfig)


class BacktestRequest(BaseModel):
    symbol: str = "BTCUSD"
    resolution: str = "15m"
    lookback_days: int = Field(default=30, ge=1, le=90)
    wallet_inr: str = "250000"
    max_buy_price_usd: str | None = None
    strategy_config: StrategyConfig = Field(default_factory=StrategyConfig)
    candles: list[dict[str, Any]] | None = None


class CreateBotRequest(BaseModel):
    name: str
    symbol: str
    environment: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET
    ltp_source: str = "AUTO_LIVE"
    manual_start_ltp_usd: str | None = None
    trigger_start_price_usd: str | None = None
    max_buy_price_usd: str | None = None
    strategy_config: StrategyConfig = Field(default_factory=StrategyConfig)
    start_immediately: bool = True


class AdjustParamsRequest(BaseModel):
    max_buy_price_usd: str | None = None
    buy_dip_pct: str | None = None
    sell_profit_pct: str | None = None
    order_size_value: str | None = None
    max_bot_margin_inr: str | None = None
    strategy_mode: str | None = None
    exit_mode: str | None = None
    tp_mode: str | None = None
    leverage: int | None = None
    funding_cushion_pct: str | None = None
    grid_window_size: int | None = Field(default=None, ge=1, le=5)
    rally_trail_when_flat: bool | None = None
    trailing_tp_callback_pct: str | None = None


class AddMarginRequest(BaseModel):
    amount_inr: str


class CancelBotRequest(BaseModel):
    close_positions_at_market: bool = False


@router.post("/simulate-dip-ladder")
async def simulate_ladder(
    request: Request,
    payload: SimulateLadderRequest,
    _user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    product = orch.products.get(payload.symbol)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {payload.symbol}")

    result = simulate_dip_ladder(
        start_price_usd=to_decimal(payload.start_price_usd),
        wallet_inr=to_decimal(payload.wallet_inr),
        cfg=payload.strategy_config,
        product=product,
        max_buy_price_usd=to_decimal(payload.max_buy_price_usd) if payload.max_buy_price_usd else None,
    )
    return json_safe(result)


@router.post("/backtest")
async def backtest_strategy(
    request: Request,
    payload: BacktestRequest,
    _user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    product = orch.products.get(payload.symbol)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {payload.symbol}")

    candles = payload.candles
    if not candles:
        adapter = await orch.get_adapter(orch.active_env, user_id=DEFAULT_ADMIN_USER_ID)
        end_ts = int(time.time())
        start_ts = end_ts - payload.lookback_days * 86400
        candles = await adapter.get_candles(payload.symbol, payload.resolution, start_ts, end_ts)

    result = run_backtest(
        candles=candles,
        product=product,
        cfg=payload.strategy_config,
        wallet_inr=to_decimal(payload.wallet_inr),
        max_buy_price_usd=to_decimal(payload.max_buy_price_usd) if payload.max_buy_price_usd else None,
    )
    await orch.repo.save_backtest(result)
    return json_safe(result)


@router.get("/exchange-preview")
async def exchange_preview(
    request: Request,
    symbol: str = "BTCUSD",
    environment: EnvironmentProfile | None = None,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Auto-fetch wallet INR balance and any pre-existing exchange position for Bot Creation preview."""
    orch = request.app.state.orchestrator
    target_env = environment or orch.active_env
    product = orch.products.get(symbol)
    adapter = await orch.get_adapter(target_env, user_id=user.user_id)

    avail_inr = ZERO
    total_inr = ZERO
    wallet_connected = False
    existing_contracts = 0
    entry_price_usd = ZERO
    unrealized_pnl_inr = ZERO

    try:
        avail_inr, total_inr = await orch.get_cached_wallet_balance_inr(
            target_env, adapter, force=True, user_id=user.user_id
        )
        wallet_connected = True
    except Exception:
        pass

    if product is not None:
        try:
            pos = await adapter.get_position(product.product_id)
            if pos:
                existing_contracts = max(0, int(Decimal(str(pos.get("size", 0)))))
                entry_price_usd = to_decimal(pos.get("entry_price"), ZERO)
                raw_upnl = to_decimal(pos.get("unrealized_pnl"), ZERO)
                settling = str(((pos.get("product") or {}).get("settling_asset") or {}).get("symbol", "USD")).upper()
                unrealized_pnl_inr = raw_upnl if settling == "INR" else (raw_upnl * Decimal("85"))
        except Exception:
            pass

    return json_safe(
        {
            "environment": target_env.value,
            "symbol": symbol,
            "wallet_connected": wallet_connected,
            "available_inr": avail_inr,
            "total_inr": total_inr,
            "existing_contracts": existing_contracts,
            "entry_price_usd": entry_price_usd,
            "unrealized_pnl_inr": unrealized_pnl_inr,
        }
    )


@router.get("")
async def list_bots(
    request: Request,
    environment: str | None = None,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bots = await orch.repo.list_bots(environment=environment, user_id=user.user_id)
    return json_safe({"bots": bots})


@router.post("")
async def create_bot(
    request: Request,
    payload: CreateBotRequest,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    product = orch.products.get(payload.symbol)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {payload.symbol}")

    # Enforce 1 active bot per symbol per Delta account
    existing_bots = await orch.repo.list_bots(environment=payload.environment.value, user_id=user.user_id)
    conflict = next(
        (b for b in existing_bots if b.symbol == payload.symbol and b.status != BotStatus.STOPPED),
        None,
    )
    if conflict is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Active bot {conflict.bot_id} already owns {payload.symbol} in {payload.environment.value}.",
        )

    adapter = await orch.get_adapter(payload.environment, user_id=user.user_id)
    if type(adapter).__name__ == "DeltaRestAdapter" and not (
        getattr(adapter, "api_key", "") and getattr(adapter, "api_secret", "")
    ):
        raise HTTPException(
            status_code=400,
            detail="Connect your Delta Exchange API Key and Secret before creating a bot.",
        )
    if payload.ltp_source == "MANUAL_START_LTP" and payload.manual_start_ltp_usd:
        start_ltp = to_decimal(payload.manual_start_ltp_usd)
    else:
        try:
            quote = await fetch_live_ticker(adapter, payload.symbol)
        except Exception:
            quote = orch.quotes_by_env.get((payload.environment, payload.symbol))
            if quote is None:
                raise
        start_ltp = effective_market_price(quote, product.tick_size) or quote.ltp

    trigger_px = to_decimal(payload.trigger_start_price_usd) if payload.trigger_start_price_usd else None
    max_buy = to_decimal(payload.max_buy_price_usd) if payload.max_buy_price_usd else None
    center = min(start_ltp, max_buy) if max_buy else start_ltp

    # Enforce strict fixed Dip/Jump grid (no trailing TP)
    cfg = payload.strategy_config.model_copy()
    cfg.strategy_mode = "RECORDED_POINT_GRID"
    cfg.exit_mode = "FIXED_LIMIT_BOOK"
    cfg.trailing_tp_callback_pct = ZERO

    bot_id = f"bot_{payload.symbol.lower()}_{uuid4().hex[:6]}"
    status = BotStatus.WAITING_TRIGGER if trigger_px else (BotStatus.ARMED_FLAT if payload.start_immediately else BotStatus.PAUSED)

    bot = BotDocument(
        bot_id=bot_id,
        user_id=user.user_id,
        name=payload.name,
        environment=payload.environment,
        symbol=payload.symbol,
        product_id=product.product_id,
        contract_value=product.contract_value,
        status=status,
        ltp_source="MANUAL_START_LTP" if payload.ltp_source == "MANUAL_START_LTP" else "AUTO_LIVE",
        initial_start_ltp_usd=start_ltp,
        trigger_start_price_usd=trigger_px,
        max_buy_price_usd=max_buy,
        center_point_usd=center,
        strategy_config=cfg,
    )
    bot.next_buy_price_usd = compute_next_buy_price(bot, [], product.tick_size)

    try:
        await adapter.set_leverage(product.product_id, payload.strategy_config.leverage)
    except Exception as exc:
        await orch.repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                user_id=user.user_id,
                severity="WARN",
                category="LEVERAGE_SET",
                bot_id=bot_id,
                message=f"Could not set {payload.strategy_config.leverage}x leverage on Delta: {exc}",
            )
        )
    try:
        avail_inr, _ = await orch.get_cached_wallet_balance_inr(
            payload.environment, adapter, force=True, user_id=user.user_id
        )
        bot.margin_state_inr.wallet_available_inr = avail_inr
    except Exception as exc:
        await orch.repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                user_id=user.user_id,
                severity="WARN",
                category="WALLET_FETCH",
                bot_id=bot_id,
                message=f"Initial wallet balance fetch failed: {exc}",
            )
        )

    await orch.repo.save_bot(bot)

    # Ensure WebSocket streams are active for this user & symbol immediately
    try:
        ws_mgr = await orch._ensure_ws_started(
            payload.environment, extra_symbols={payload.symbol}, user_id=user.user_id
        )
        await ws_mgr.ensure_symbol_subscribed(payload.symbol)
    except Exception:
        pass

    # Immediately inspect exchange holdings, adopt any pre-existing lots & place initial SxS grid
    try:
        async with orch._get_bot_lock(bot.bot_id):
            await reconcile_bot_with_exchange(bot, orch.repo, adapter, product, run_startup_catchup=False)
            latest = await orch.repo.get_bot(bot.bot_id, user_id=user.user_id)
            if latest is not None:
                bot = latest
    except Exception as exc:
        bot.last_safeguard_reason = f"EXCHANGE_SYNC_PENDING: {exc}"
        await orch.repo.save_bot(bot)
        await orch.repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                user_id=user.user_id,
                severity="WARN",
                category="BOT_CREATE_SYNC",
                bot_id=bot.bot_id,
                message=f"Initial exchange sync failed (verify Live API keys): {exc}",
            )
        )

    await orch.broadcast({"event": "bot_status_changed", "data": {"bot_id": bot.bot_id}}, user_id=user.user_id)
    return json_safe({"bot": bot})


@router.get("/{bot_id}/history")
async def get_bot_exchange_history(
    request: Request,
    bot_id: str,
    start_ts: str | None = None,
    end_ts: str | None = None,
    limit: int = 100,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Fetch live Order History & Fills directly from Delta Exchange for a coin and time window."""
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    start_us = parse_timestamp_us(start_ts)
    end_us = parse_timestamp_us(end_ts)
    try:
        hist = await fetch_exchange_history_for_bot(
            orch, bot, start_time_us=start_us, end_time_us=end_us, page_size=min(limit, 200)
        )
        return json_safe(hist)
    except Exception as exc:
        return json_safe(
            {
                "source": "offline_fallback",
                "error": str(exc),
                "symbol": bot.symbol,
                "product_id": bot.product_id,
                "trades": await orch.repo.list_trades(bot_id=bot_id, limit=limit, user_id=bot.user_id),
                "orders_history": [],
                "summary": {
                    "buys_count": 0,
                    "sells_count": 0,
                    "filled_orders_count": 0,
                    "cancelled_orders_count": 0,
                    "total_fees_inr": "0.00",
                    "total_gst_inr": "0.00",
                    "realized_pnl_inr": "0.00",
                },
            }
        )


@router.get("/{bot_id}")
async def get_bot_detail(
    request: Request,
    bot_id: str,
    start_ts: str | None = None,
    end_ts: str | None = None,
    limit: int = 100,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    lots = await orch.repo.list_lots(bot_id, only_open=False, user_id=bot.user_id)
    exec_points = await orch.repo.list_execution_points(bot_id, limit=200)
    pnl_ledger = await orch.repo.list_pnl_entries(bot_id=bot_id, limit=200, user_id=bot.user_id)
    start_us = parse_timestamp_us(start_ts)
    end_us = parse_timestamp_us(end_ts)

    exchange_open_orders: list[dict[str, Any]] = []
    hist_payload: dict[str, Any] = {
        "source": "offline_fallback",
        "trades": [],
        "orders_history": [],
        "summary": {
            "buys_count": 0,
            "sells_count": 0,
            "filled_orders_count": 0,
            "cancelled_orders_count": 0,
            "total_fees_inr": "0.00",
            "total_gst_inr": "0.00",
            "realized_pnl_inr": "0.00",
        },
    }
    try:
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        raw_orders_res, hist_res = await asyncio.gather(
            adapter.get_open_orders(product_id=bot.product_id),
            fetch_exchange_history_for_bot(
                orch, bot, start_time_us=start_us, end_time_us=end_us, page_size=min(limit, 200)
            ),
            return_exceptions=True,
        )
        raw_orders = raw_orders_res if isinstance(raw_orders_res, list) else []
        if isinstance(hist_res, dict):
            hist_payload = hist_res
        else:
            hist_payload["trades"] = await orch.repo.list_trades(bot_id=bot_id, limit=limit, user_id=bot.user_id)

        prefix = bot_order_prefix(bot.bot_id)
        lot_exit_oids = {l.exit_order_id for l in lots if l.exit_order_id}
        window_oids = {
            oid
            for oid in (
                [s.exchange_order_id for s in bot.active_buy_orders]
                + [s.exchange_order_id for s in bot.active_sell_orders]
            )
            if oid
        }
        for o in raw_orders:
            raw_pid = o.get("product_id")
            if raw_pid is not None and int(raw_pid) != bot.product_id:
                continue
            oid_str = str(o.get("id") or "")
            coid_str = str(o.get("client_order_id") or "")
            is_bot = (
                coid_str.startswith(prefix)
                or oid_str == (bot.active_buy_exchange_oid or "")
                or oid_str == (bot.active_sell_exchange_oid or "")
                or oid_str in lot_exit_oids
                or oid_str in window_oids
            )
            exchange_open_orders.append(
                {
                    "id": oid_str,
                    "client_order_id": coid_str,
                    "product_id": o.get("product_id"),
                    "symbol": o.get("product_symbol") or bot.symbol,
                    "side": o.get("side"),
                    "order_type": o.get("order_type") or "limit_order",
                    "size": o.get("size"),
                    "unfilled_size": o.get("unfilled_size") or o.get("size"),
                    "limit_price": o.get("limit_price"),
                    "stop_price": o.get("stop_price"),
                    "reduce_only": bool(o.get("reduce_only")),
                    "post_only": bool(o.get("post_only")),
                    "state": o.get("state") or "open",
                    "is_bot_order": is_bot,
                    "created_at": o.get("created_at"),
                }
            )
    except Exception:
        hist_payload["trades"] = await orch.repo.list_trades(bot_id=bot_id, limit=limit, user_id=bot.user_id)

    return json_safe(
        {
            "bot": bot,
            "open_lots": [l for l in lots if l.remaining_contracts > 0],
            "closed_lots": [l for l in lots if l.remaining_contracts == 0],
            "execution_points": exec_points,
            "trades": hist_payload.get("trades", []),
            "orders_history": hist_payload.get("orders_history", []),
            "history_summary": hist_payload.get("summary"),
            "history_source": hist_payload.get("source"),
            "pnl_ledger": pnl_ledger,
            "exchange_open_orders": exchange_open_orders,
        }
    )


@router.delete("/{bot_id}/exchange-orders/{order_id}")
async def cancel_exchange_order(
    request: Request,
    bot_id: str,
    order_id: str,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Cancel a specific open order on Delta Exchange (bot or manual blocking order) and reconcile."""
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    product = orch.products.get(bot.symbol)
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        await adapter.cancel_order(order_id, bot.product_id)
        bot.active_buy_orders = [b for b in bot.active_buy_orders if b.exchange_order_id != order_id]
        bot.active_sell_orders = [s for s in bot.active_sell_orders if s.exchange_order_id != order_id]
        sync_primary_order_fields(bot)
        bot.last_safeguard_reason = None
        await orch.repo.save_bot(bot)
        if product is not None:
            try:
                await reconcile_bot_with_exchange(bot, orch.repo, adapter, product, run_startup_catchup=False)
            except Exception:
                pass
    orch.invalidate_wallet_cache(bot.environment, user_id=bot.user_id)
    await orch.broadcast({"event": "bot_status_changed", "data": {"bot_id": bot_id}}, user_id=bot.user_id)
    return json_safe({"cancelled_order_id": order_id, "bot": bot})


async def _resolve_latest_product(orch: Any, adapter: Any, symbol: str) -> ProductSpec | None:
    """Refresh uncached product specs best-effort so live `contract_value` changes are caught right away."""
    try:
        products = await fetch_live_products(adapter)
        if products:
            for p in products:
                orch.products[p.symbol] = p
            await orch.repo.upsert_products(products)
    except Exception:
        pass
    return orch.products.get(symbol)


async def _cancel_active_bot_orders(adapter: Any, bot: BotDocument) -> None:
    """Cancel every resting buy/sell order across all 5x5 rungs + legacy OIDs."""
    await cancel_all_grid_orders(bot, adapter, repo=None)


@router.post("/{bot_id}/pause")
async def pause_bot(
    request: Request,
    bot_id: str,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    if bot.status == BotStatus.CONTRACT_SIZE_HALTED:
        return json_safe({"bot": bot})
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        prefix = bot_order_prefix(bot.bot_id)
        buy_oids: list[str] = [b.exchange_order_id for b in bot.active_buy_orders if b.exchange_order_id]
        if bot.active_buy_exchange_oid:
            buy_oids.append(bot.active_buy_exchange_oid)
        try:
            for o in await adapter.get_open_orders(product_id=bot.product_id):
                raw_pid = o.get("product_id")
                if raw_pid is not None and int(raw_pid) != bot.product_id:
                    continue
                if str(o.get("side", "")).lower() == "buy" and str(o.get("client_order_id") or "").startswith(prefix):
                    oid = str(o.get("id") or "")
                    if oid:
                        buy_oids.append(oid)
        except Exception:
            pass
        await _cancel_orders_parallel(adapter, bot.product_id, buy_oids)
        bot.active_buy_orders.clear()
        sync_primary_order_fields(bot)
        bot.status = BotStatus.PAUSED
        bot.updated_at = datetime.now(timezone.utc)
        await orch.repo.save_bot(bot)
    await orch.broadcast(
        {"event": "bot_status_changed", "data": {"bot_id": bot_id, "status": bot.status.value}},
        user_id=bot.user_id,
    )
    return json_safe({"bot": bot})


@router.post("/{bot_id}/resume")
async def resume_bot(
    request: Request,
    bot_id: str,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        product = await _resolve_latest_product(orch, adapter, bot.symbol)
        lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
        now = datetime.now(timezone.utc)
        await acknowledge_contract_size_change(bot, lots, orch.repo, product, now)
        bot.cooldown_until = None
        bot.status = BotStatus.HOLDING_ACTIVE if lots else BotStatus.ARMED_FLAT
        bot.updated_at = now
        await orch.repo.save_bot(bot)
        try:
            ws_mgr = await orch._ensure_ws_started(
                bot.environment, extra_symbols={bot.symbol}, user_id=bot.user_id
            )
            await ws_mgr.ensure_symbol_subscribed(bot.symbol)
        except Exception:
            pass
        if product is not None:
            try:
                await reconcile_bot_with_exchange(bot, orch.repo, adapter, product, run_startup_catchup=False)
                latest = await orch.repo.get_bot(bot_id, user_id=bot.user_id)
                if latest is not None:
                    bot = latest
            except Exception as exc:
                await orch.repo.log_event(
                    SystemEvent(
                        event_id=f"evt_{uuid4().hex[:10]}",
                        user_id=bot.user_id,
                        severity="WARN",
                        category="BOT_RESUME_SYNC",
                        bot_id=bot_id,
                        message=f"Resume reconcile warning: {exc}",
                    )
                )
    await orch.broadcast(
        {"event": "bot_status_changed", "data": {"bot_id": bot_id, "status": bot.status.value}},
        user_id=bot.user_id,
    )
    return json_safe({"bot": bot})


@router.post("/{bot_id}/add-margin")
async def add_margin(
    request: Request,
    bot_id: str,
    payload: AddMarginRequest,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    amount = to_decimal(payload.amount_inr)
    if amount <= ZERO:
        raise HTTPException(status_code=400, detail="amount_inr must be positive")
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        await adapter.change_margin(bot.product_id, amount)
        orch.invalidate_wallet_cache(bot.environment, user_id=bot.user_id)
        bot.margin_state_inr.extra_margin_added_inr += amount
        if bot.status == BotStatus.FUNDS_EXHAUSTED_HOLDING:
            lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
            bot.status = BotStatus.HOLDING_ACTIVE if lots else BotStatus.ARMED_FLAT
            bot.margin_state_inr.funds_exhausted = False
        await orch.repo.save_bot(bot)
    return json_safe({"bot": bot})


@router.post("/{bot_id}/adjust-params")
async def adjust_params(
    request: Request,
    bot_id: str,
    payload: AdjustParamsRequest,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        product = await _resolve_latest_product(orch, adapter, bot.symbol)
        now = datetime.now(timezone.utc)
        open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
        await acknowledge_contract_size_change(bot, open_lots, orch.repo, product, now)
        if bot.status == BotStatus.CONTRACT_SIZE_HALTED:
            bot.status = BotStatus.HOLDING_ACTIVE if open_lots else BotStatus.ARMED_FLAT
        await cancel_all_grid_orders(bot, adapter, repo=None)
        if payload.max_buy_price_usd is not None:
            bot.max_buy_price_usd = to_decimal(payload.max_buy_price_usd) if payload.max_buy_price_usd else None
        if payload.buy_dip_pct is not None:
            bot.strategy_config.buy_dip_pct = to_decimal(payload.buy_dip_pct)
        if payload.sell_profit_pct is not None:
            bot.strategy_config.sell_profit_pct = to_decimal(payload.sell_profit_pct)
        if payload.order_size_value is not None:
            bot.strategy_config.order_size_value = to_decimal(payload.order_size_value)
        if payload.max_bot_margin_inr is not None:
            bot.strategy_config.max_bot_margin_inr = to_decimal(payload.max_bot_margin_inr) if payload.max_bot_margin_inr else None
        # Fixed Dip/Jump Grid mode only (no trailing TP)
        bot.strategy_config.strategy_mode = "RECORDED_POINT_GRID"
        bot.strategy_config.exit_mode = "FIXED_LIMIT_BOOK"
        bot.strategy_config.trailing_tp_callback_pct = ZERO
        if payload.tp_mode in {"STRICT_GROSS_PCT", "NET_AFTER_FEES_GST_FUNDING"}:
            bot.strategy_config.tp_mode = payload.tp_mode  # type: ignore[assignment]
        if payload.funding_cushion_pct is not None:
            bot.strategy_config.funding_cushion_pct = to_decimal(payload.funding_cushion_pct)
        if payload.grid_window_size is not None:
            bot.strategy_config.grid_window_size = payload.grid_window_size
        if payload.rally_trail_when_flat is not None:
            bot.strategy_config.rally_trail_when_flat = payload.rally_trail_when_flat
        if payload.leverage is not None and 1 <= payload.leverage <= 20:
            bot.strategy_config.leverage = payload.leverage
            try:
                await adapter.set_leverage(bot.product_id, payload.leverage)
            except Exception as exc:
                await orch.repo.log_event(
                    SystemEvent(
                        event_id=f"evt_{uuid4().hex[:10]}",
                        user_id=bot.user_id,
                        severity="WARN",
                        category="LEVERAGE_SET",
                        bot_id=bot_id,
                        message=f"Could not update {payload.leverage}x leverage on Delta: {exc}",
                    )
                )
        if product is not None:
            open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
            bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
            bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
        bot.updated_at = datetime.now(timezone.utc)
        await orch.repo.save_bot(bot)
        if product is not None:
            try:
                await reconcile_bot_with_exchange(bot, orch.repo, adapter, product, run_startup_catchup=False)
            except Exception as exc:
                bot.last_safeguard_reason = f"EXCHANGE_SYNC_PENDING: {exc}"
                await orch.repo.save_bot(bot)
    await orch.broadcast({"event": "bot_status_changed", "data": {"bot_id": bot_id}}, user_id=bot.user_id)
    return json_safe({"bot": bot})


@router.post("/{bot_id}/refresh-orders")
async def refresh_bot_orders(
    request: Request,
    bot_id: str,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """
    Cancel every active bot order on Delta Exchange, forget old order/lot baseline so the bot opens
    like first creation around true live market price (snapping stale last-trade prints inside Bid/Ask),
    and immediately place a clean symmetric SxS sliding grid.
    """
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    if bot.status == BotStatus.STOPPED:
        raise HTTPException(status_code=400, detail="Cannot refresh orders on a stopped bot")

    now = datetime.now(timezone.utc)
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        product = await _resolve_latest_product(orch, adapter, bot.symbol)
        if product is None:
            raise HTTPException(status_code=404, detail=f"Unknown symbol: {bot.symbol}")

        pre_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
        if await ensure_bot_contract_size_safe(bot, pre_lots, orch.repo, adapter, product, now) or bot.status == BotStatus.CONTRACT_SIZE_HALTED:
            await orch.broadcast(
                {"event": "bot_status_changed", "data": {"bot_id": bot_id, "status": bot.status.value}},
                user_id=bot.user_id,
            )
            raise HTTPException(
                status_code=409,
                detail=bot.last_safeguard_reason or "Contract size changed on Delta — edit lot quantity and Restart first",
            )

        cancelled_orders = await cancel_all_grid_orders(bot, adapter, repo=None)
        clear_crossing_guard(bot_id)
        bot.last_safeguard_reason = None
        bot.cooldown_until = None
        bot.active_sell_trailing_peak_usd = None
        bot.trigger_start_price_usd = None

        # Settle any just-executed fills & exchange holdings delta BEFORE resetting C so lots stay 100% synced
        try:
            await reconcile_bot_with_exchange(
                bot, orch.repo, adapter, product, run_startup_catchup=False, place_orders=False
            )
            latest_after_sync = await orch.repo.get_bot(bot_id, user_id=bot.user_id)
            if latest_after_sync is not None:
                bot = latest_after_sync
        except Exception:
            pass

        bot.active_buy_orders = []
        bot.active_sell_orders = []
        sync_primary_order_fields(bot)

        # Forget prior bot-lot baseline so Refresh opens fresh symmetric Dip/Jump orders like first creation,
        # while Option B cost floors protect every new Buy executed from this point forward.
        open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
        for lot in open_lots:
            if lot.remaining_contracts > 0 and not lot.is_adopted:
                lot.is_adopted = True
                lot.updated_at = now
                await orch.repo.save_lot(lot)

        orch.invalidate_wallet_cache(bot.environment, user_id=bot.user_id)
        quote_res, oo_res, pos_res, wallet_res = await asyncio.gather(
            fetch_live_ticker(adapter, bot.symbol),
            adapter.get_open_orders(product_id=bot.product_id),
            adapter.get_position(product_id=bot.product_id),
            orch.get_cached_wallet_balance_inr(bot.environment, adapter, force=True, user_id=bot.user_id),
            return_exceptions=True,
        )

        quote = (
            quote_res
            if isinstance(quote_res, MarketQuote)
            else (orch.quotes.get(bot.symbol) or MarketQuote(
                symbol=bot.symbol,
                ltp=bot.last_observed_ltp_usd or bot.center_point_usd,
                mark_price=bot.last_observed_ltp_usd or bot.center_point_usd,
                best_bid=bot.last_observed_ltp_usd or bot.center_point_usd,
                best_ask=bot.last_observed_ltp_usd or bot.center_point_usd,
            ))
        )
        live_ltp = effective_market_price(quote, product.tick_size)
        if live_ltp <= ZERO:
            live_ltp = bot.last_observed_ltp_usd or bot.center_point_usd
        effective_quote = quote.model_copy(update={"ltp": live_ltp}) if (live_ltp > ZERO and live_ltp != quote.ltp) else quote
        if live_ltp > ZERO:
            orch.quotes[bot.symbol] = effective_quote
            orch.quotes_by_env[(bot.environment, bot.symbol)] = effective_quote

        raw_open_orders = oo_res if isinstance(oo_res, list) else []
        exchange_open_orders = [
            o
            for o in raw_open_orders
            if o.get("product_id") is None or int(o["product_id"]) == bot.product_id
        ]
        avail_inr = wallet_res[0] if isinstance(wallet_res, tuple) else bot.margin_state_inr.wallet_available_inr
        bot.margin_state_inr.wallet_available_inr = avail_inr

        prev_center = bot.center_point_usd
        bot.center_point_usd = live_ltp
        bot.last_observed_ltp_usd = live_ltp
        bot.last_best_bid_usd = effective_quote.best_bid
        bot.last_best_ask_usd = effective_quote.best_ask

        local_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
        exch_held = (
            max(0, int(Decimal(str(pos_res.get("size", 0)))))
            if isinstance(pos_res, dict)
            else local_held
        )

        above_ceiling = bot.max_buy_price_usd is not None and live_ltp > bot.max_buy_price_usd
        allow_buys = (bot.status != BotStatus.PAUSED) and (not above_ceiling)

        async def _fresh_wallet() -> Decimal:
            try:
                av, _ = await orch.get_cached_wallet_balance_inr(
                    bot.environment, adapter, force=True, user_id=bot.user_id
                )
                bot.margin_state_inr.wallet_available_inr = av
                return av
            except Exception:
                return bot.margin_state_inr.wallet_available_inr

        grid_res = await sync_sliding_grid_with_exchange(
            bot=bot,
            open_lots=open_lots,
            repo=orch.repo,
            adapter=adapter,
            product=product,
            quote=effective_quote,
            book=orch.orderbooks.get(bot.symbol),
            exchange_open_orders=exchange_open_orders,
            exch_long_qty=exch_held,
            wallet_avail_inr=avail_inr,
            now=now,
            allow_buys=allow_buys,
            force_sell_first=False,
            immediate_fill_cb=lambda f, o: orch._process_exchange_fill_locked(
                bot.environment, f, bot, open_lots, o, product
            ),
            wallet_lock=orch.wallet_margin_lock,
            fresh_wallet_cb=_fresh_wallet,
            allow_crossing=False,
        )

        if grid_res.get("needs_reconcile") or grid_res.get("any_fill"):
            await orch.repo.save_bot(bot)
            await reconcile_bot_with_exchange(bot, orch.repo, adapter, product, run_startup_catchup=False)
            latest_after_fill = await orch.repo.get_bot(bot_id, user_id=bot.user_id)
            if latest_after_fill is not None:
                bot = latest_after_fill
            open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
            exch_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
        else:
            bot.margin_state_inr.funds_exhausted = grid_res["funds_exhausted"]
            if bot.status != BotStatus.PAUSED:
                if above_ceiling:
                    bot.status = BotStatus.UPPER_LIMIT_SELL_ONLY
                elif grid_res["funds_exhausted"] and not bot.active_buy_orders:
                    bot.status = BotStatus.FUNDS_EXHAUSTED_HOLDING
                elif exch_held > 0:
                    bot.status = BotStatus.HOLDING_ACTIVE
                else:
                    bot.status = BotStatus.ARMED_FLAT

            recompute_exchange_position_summary(bot, open_lots, product)
            bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
            bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
            bot.updated_at = now
            await orch.repo.save_bot(bot)

        await orch.repo.add_execution_point(
            ExecutionPoint(
                event_id=f"exec_{uuid4().hex[:10]}",
                user_id=bot.user_id,
                bot_id=bot.bot_id,
                action="REFRESH_RESET_GRID",
                contracts_delta=0,
                net_contracts_after=exch_held,
                execution_price_usd=live_ltp,
                prev_center_usd=prev_center,
                new_center_usd=bot.center_point_usd,
                next_buy_after_usd=bot.next_buy_price_usd,
                next_sell_after_usd=bot.next_sell_price_usd,
                executed_at=now,
            )
        )
        await orch.repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                user_id=bot.user_id,
                severity="INFO",
                category="BOT_REFRESH_GRID",
                bot_id=bot_id,
                message=(
                    f"Refreshed grid around live LTP {live_ltp} (prev C={prev_center}): "
                    f"cancelled {cancelled_orders}, placed {grid_res['placed_sells']}S / {grid_res['placed_buys']}B."
                ),
            )
        )

    orch.invalidate_wallet_cache(bot.environment, user_id=bot.user_id)
    await orch.broadcast({"event": "bot_status_changed", "data": {"bot_id": bot_id}}, user_id=bot.user_id)
    return json_safe(
        {
            "bot": bot,
            "cancelled_orders": cancelled_orders,
            "placed_buys": grid_res["placed_buys"],
            "placed_sells": grid_res["placed_sells"],
            "new_center_usd": bot.center_point_usd,
        }
    )


async def _stop_bot_impl(
    request: Request, bot_id: str, payload: CancelBotRequest, user: UserAccount
) -> dict:
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    product = orch.products.get(bot.symbol)
    async with orch._get_bot_lock(bot_id):
        adapter = await orch.get_adapter(bot.environment, user_id=bot.user_id)
        await _cancel_active_bot_orders(adapter, bot)

        if payload.close_positions_at_market and product is not None:
            open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
            quote = orch.quotes.get(bot.symbol) or await adapter.get_ticker(bot.symbol)
            pos = await adapter.get_position(bot.product_id)
            exch_qty = max(0, int(Decimal(str(pos.get("size", 0))))) if pos else sum(
                l.remaining_contracts for l in open_lots if l.remaining_contracts > 0
            )
            exit_px = quote.best_bid if quote.best_bid > ZERO else quote.ltp
            if exch_qty > 0:
                bot.order_nonce += 1
                coid = build_client_order_id(bot.bot_id, bot.sequence_counter + 1, "sell", suffix=f"mkt_{bot.order_nonce % 1000}")
                try:
                    resp = await adapter.place_order(
                        product_id=bot.product_id,
                        size=exch_qty,
                        side="sell",
                        limit_price=exit_px,
                        client_order_id=coid,
                        post_only=False,
                        reduce_only=True,
                        order_type="market_order",
                    )
                    if resp.get("immediate_fill"):
                        f = resp["immediate_fill"]
                        exit_px = to_decimal(f.get("price"), exit_px) or exit_px
                except Exception as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Market close failed on Delta Exchange for {bot.symbol}: {exc}",
                    ) from exc

            for lot in open_lots:
                if lot.remaining_contracts > 0:
                    ep = apply_sell_fill(
                        bot, open_lots, lot, exit_px, lot.remaining_contracts,
                        ZERO, ZERO, product, datetime.now(timezone.utc), is_manual_override=True
                    )
                    await orch.repo.save_lot(lot)
                    await orch.repo.add_execution_point(ep)
            recompute_exchange_position_summary(bot, open_lots, product)

        bot.status = BotStatus.STOPPED
        bot.updated_at = datetime.now(timezone.utc)
        await orch.repo.save_bot(bot)
    orch.invalidate_wallet_cache(bot.environment, user_id=bot.user_id)
    await orch.broadcast(
        {"event": "bot_status_changed", "data": {"bot_id": bot_id, "status": "STOPPED"}},
        user_id=bot.user_id,
    )
    return json_safe({"bot": bot})


@router.post("/{bot_id}/cancel")
async def cancel_bot(
    request: Request,
    bot_id: str,
    payload: CancelBotRequest | None = None,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    return await _stop_bot_impl(request, bot_id, payload or CancelBotRequest(), user)


@router.post("/{bot_id}/stop")
async def stop_bot(
    request: Request,
    bot_id: str,
    payload: CancelBotRequest | None = None,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    return await _stop_bot_impl(request, bot_id, payload or CancelBotRequest(), user)


@router.delete("/{bot_id}")
async def delete_bot(
    request: Request,
    bot_id: str,
    purge_history: bool = False,
    user: UserAccount = Depends(require_current_user),
) -> dict:
    """Safely cancel any open bot orders and delete the bot configuration/state from storage."""
    orch = request.app.state.orchestrator
    bot = await orch.repo.get_bot(bot_id, user_id=user.user_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")

    owner_id = bot.user_id
    async with orch._get_bot_lock(bot_id):
        try:
            adapter = await orch.get_adapter(bot.environment, user_id=owner_id)
            await _cancel_active_bot_orders(adapter, bot)
            open_lots = await orch.repo.list_lots(bot_id, only_open=True, user_id=owner_id)
            for lot in open_lots:
                if lot.exit_order_id:
                    try:
                        await adapter.cancel_order(lot.exit_order_id, bot.product_id)
                    except Exception:
                        pass
        except Exception:
            pass
        deleted = await orch.repo.delete_bot(bot_id, purge_history=purge_history)

    orch.bot_locks.pop(bot_id, None)
    clear_crossing_guard(bot_id)
    orch.invalidate_wallet_cache(bot.environment, user_id=owner_id)
    await orch.broadcast(
        {"event": "bot_status_changed", "data": {"bot_id": bot_id, "deleted": deleted}},
        user_id=owner_id,
    )
    return json_safe({"deleted": deleted, "bot_id": bot_id})
