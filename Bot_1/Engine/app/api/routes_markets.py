"""Market discovery, live ticker/orderbook, and historical OHLCV candles endpoints."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api import json_safe
from app.api.auth import require_api_auth
from app.models.domain import DEFAULT_ADMIN_USER_ID

router = APIRouter(prefix="/api/v1/markets", tags=["markets"], dependencies=[Depends(require_api_auth)])


@router.get("/products")
async def list_products(request: Request, refresh: bool = False) -> dict:
    orch = request.app.state.orchestrator
    if refresh or not orch.products:
        try:
            adapter = await orch.get_adapter(orch.active_env, user_id=DEFAULT_ADMIN_USER_ID)
            products = await adapter.get_products()
            for p in products:
                orch.products[p.symbol] = p
            await orch.repo.upsert_products(products)
        except Exception as exc:
            if not orch.products:
                raise HTTPException(status_code=502, detail=f"Failed to fetch products: {exc}") from exc

    # Pin BTCUSD & ETHUSD at top, then alphabetical
    items = sorted(
        orch.products.values(),
        key=lambda p: (0 if p.symbol == "BTCUSD" else (1 if p.symbol == "ETHUSD" else 2), p.symbol),
    )
    return json_safe({"products": items})


@router.get("/candles")
async def get_candles(
    request: Request,
    symbol: str = Query(default="BTCUSD"),
    resolution: str = Query(default="15m"),
    start: int | None = Query(default=None),
    end: int | None = Query(default=None),
) -> dict:
    orch = request.app.state.orchestrator
    now_s = int(time.time())
    end_ts = end or now_s
    start_ts = start or (end_ts - 7 * 86400)
    adapter = await orch.get_adapter(orch.active_env, user_id=DEFAULT_ADMIN_USER_ID)
    try:
        candles = await adapter.get_candles(symbol, resolution, start_ts, end_ts)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch candles: {exc}") from exc
    return json_safe({"symbol": symbol, "resolution": resolution, "candles": candles})


@router.get("/orderbook/{symbol}")
async def get_orderbook(request: Request, symbol: str) -> dict:
    orch = request.app.state.orchestrator
    ws_mgr = orch.ws_managers.get(orch.active_env)
    if ws_mgr is not None:
        await ws_mgr.ensure_symbol_subscribed(symbol)

    quote = orch.quotes.get(symbol)
    book = orch.orderbooks.get(symbol)
    if quote is None:
        try:
            adapter = await orch.get_adapter(orch.active_env)
            quote = await adapter.get_ticker(symbol)
            orch.quotes[symbol] = quote
            book = await adapter.get_l2_orderbook(symbol)
            orch.orderbooks[symbol] = book
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Quote unavailable for {symbol}: {exc}") from exc

    return json_safe({"quote": quote, "orderbook": book})
