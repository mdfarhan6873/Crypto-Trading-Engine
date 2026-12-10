"""Shared 5x5 Sliding Window Grid order reconciler for both live ticks and periodic reconciliation."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime
from decimal import Decimal
from typing import Any, Awaitable, Callable
from uuid import uuid4

from app.adapters.base import ExchangeAdapter
from app.core.center_engine import (
    build_desired_buy_slots,
    build_desired_sell_slots,
    compute_next_buy_price,
    compute_next_sell_price,
    compute_usable_inr_budget,
    sync_primary_order_fields,
)
from app.core.safeguards import evaluate_buy_safeguards
from app.db.repositories import TradingRepository
from app.models.domain import (
    BotDocument,
    BotStatus,
    GridOrderSlot,
    L2OrderBook,
    MarketQuote,
    OrderRecord,
    OrderSide,
    PositionLot,
    ProductSpec,
    SystemEvent,
)
from app.utils.decimal_math import ZERO, calc_slot_margin_inr, ceil_to_tick, floor_to_tick, to_decimal

logger = logging.getLogger(__name__)

# Hard defense-in-depth anti-loop guard for BOTH Buy and Sell crossing (post_only=False) orders:
# 1) Never place two crossing orders for the exact same (bot_id, side, Center C, target_px)
#    while Center C has not moved (30s lock).
# 2) Never exceed MAX_CROSSING_ORDERS_PER_MINUTE crossing orders per side within 60 seconds.
SAME_CENTER_CROSSING_LOCK_SEC = 30.0
CROSSING_BURST_WINDOW_SEC = 60.0
MAX_CROSSING_ORDERS_PER_MINUTE = 8

_LAST_CROSSING_ORDER: dict[tuple[str, str], tuple[Decimal, Decimal, float, str]] = {}
_RECENT_CROSSING_ORDERS: dict[tuple[str, str], list[float]] = {}


def clear_crossing_guard(bot_id: str) -> None:
    """Clear per-bot Buy & Sell crossing guard state (on bot delete, refresh, or test cleanup)."""
    for side in ("buy", "sell"):
        _LAST_CROSSING_ORDER.pop((bot_id, side), None)
        _RECENT_CROSSING_ORDERS.pop((bot_id, side), None)


def _can_place_crossing_order(
    bot_id: str, side: str, center_usd: Decimal, target_px: Decimal
) -> tuple[bool, str | None]:
    now_m = time.monotonic()
    key = (bot_id, side)
    prev = _LAST_CROSSING_ORDER.get(key)
    if prev is not None:
        prev_c, prev_px, prev_ts, _ = prev
        if prev_c == center_usd and prev_px == target_px and (now_m - prev_ts) < SAME_CENTER_CROSSING_LOCK_SEC:
            return False, f"DUPLICATE_CROSSING_{side.upper()}_BLOCKED (C={center_usd}, px={target_px})"

    recent = [ts for ts in _RECENT_CROSSING_ORDERS.get(key, []) if (now_m - ts) < CROSSING_BURST_WINDOW_SEC]
    _RECENT_CROSSING_ORDERS[key] = recent
    if len(recent) >= MAX_CROSSING_ORDERS_PER_MINUTE:
        return False, f"RUNAWAY_CROSSING_{side.upper()}_CIRCUIT_BREAKER ({len(recent)} crossing {side}s in 60s)"
    return True, None


def _record_crossing_order(
    bot_id: str, side: str, center_usd: Decimal, target_px: Decimal, ex_oid: str = ""
) -> None:
    now_m = time.monotonic()
    key = (bot_id, side)
    _LAST_CROSSING_ORDER[key] = (center_usd, target_px, now_m, ex_oid)
    recent = [ts for ts in _RECENT_CROSSING_ORDERS.get(key, []) if (now_m - ts) < CROSSING_BURST_WINDOW_SEC]
    recent.append(now_m)
    _RECENT_CROSSING_ORDERS[key] = recent


def _is_full_immediate_fill(resp: dict[str, Any]) -> bool:
    resp_state = str(resp.get("state", "")).lower()
    if resp_state == "closed":
        return True
    raw_unfilled = resp.get("unfilled_size")
    if raw_unfilled is not None and str(raw_unfilled).strip() != "":
        try:
            return int(Decimal(str(raw_unfilled))) == 0
        except Exception:
            return False
    return False


def _synthesize_immediate_fill_from_order_resp(
    resp: dict[str, Any],
    ord_rec: OrderRecord,
    fallback_px: Decimal,
    post_only: bool,
) -> dict[str, Any]:
    """Build a fill payload directly from real Delta POST /v2/orders closed response so C moves immediately."""
    avg_px = to_decimal(resp.get("average_fill_price"), ZERO)
    if avg_px <= ZERO:
        avg_px = to_decimal(resp.get("limit_price"), fallback_px) or fallback_px
    fill_payload: dict[str, Any] = {
        "fill_id": f"ordfill_{ord_rec.exchange_order_id or ord_rec.client_order_id}",
        "order_id": ord_rec.exchange_order_id or "",
        "client_order_id": ord_rec.client_order_id,
        "product_id": ord_rec.product_id,
        "side": ord_rec.side.value,
        "price": str(avg_px),
        "size": ord_rec.size,
        "role": "maker" if post_only else "taker",
    }
    raw_comm = resp.get("paid_commission")
    if raw_comm is not None and str(raw_comm).strip() != "" and to_decimal(raw_comm, ZERO) != ZERO:
        fill_payload["commission"] = str(raw_comm)
        fill_payload["settling_asset_symbol"] = "USD"
    return fill_payload


def bot_order_prefix(bot_id: str) -> str:
    """Collision-free 6-hex prefix unique to a specific bot_id."""
    digest = hashlib.sha1(bot_id.encode("utf-8")).hexdigest()[:6]
    return f"b1_{digest}"


def build_client_order_id(
    bot_id: str,
    seq_no: int,
    side: str,
    retry: int = 0,
    suffix: str | None = None,
) -> str:
    """Deterministic <= 32 char client_order_id for idempotent Delta Exchange orders."""
    s_flag = "b" if side == "buy" else "s"
    sfx = f"_{suffix}" if suffix else ""
    return f"{bot_order_prefix(bot_id)}_s{seq_no:04d}_{s_flag}{retry}{sfx}"[:32]


def is_within_delta_price_band(mark_or_bid: Decimal, target_sell: Decimal) -> bool:
    """Delta Exchange rejects reduce_only sells placed far above current mark price."""
    if mark_or_bid <= ZERO or target_sell <= ZERO:
        return True
    return mark_or_bid >= target_sell * Decimal("0.94")


def _prices_match(a: Decimal | None, b: Decimal | None, tick: Decimal) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= (tick / Decimal("2"))


def _match_slot_to_open_orders(
    slot: GridOrderSlot,
    open_orders: list[dict[str, Any]],
    used_oids: set[str],
    tick: Decimal,
) -> dict[str, Any] | None:
    """Find a matching open exchange order for `slot` by exchange_order_id, client_order_id, or exact price."""
    for o in open_orders:
        oid = str(o.get("id") or "")
        if not oid or oid in used_oids:
            continue
        coid = str(o.get("client_order_id") or "")
        if slot.exchange_order_id and oid == slot.exchange_order_id:
            return o
        if slot.client_order_id and coid == slot.client_order_id:
            return o
    for o in open_orders:
        oid = str(o.get("id") or "")
        if not oid or oid in used_oids:
            continue
        px = to_decimal(o.get("limit_price"), ZERO)
        if _prices_match(px, slot.target_price_usd, tick):
            return o
    return None


async def _cancel_orders_parallel(adapter: ExchangeAdapter, product_id: int, order_ids: list[str]) -> int:
    """Cancel distinct open orders concurrently so post-fill grid adjustments stay sub-RTT."""
    unique_ids = list(dict.fromkeys(oid for oid in order_ids if oid))
    if not unique_ids:
        return 0
    results = await asyncio.gather(
        *(adapter.cancel_order(oid, product_id) for oid in unique_ids),
        return_exceptions=True,
    )
    return sum(1 for r in results if not isinstance(r, Exception))


async def cancel_all_grid_orders(
    bot: BotDocument,
    adapter: ExchangeAdapter,
    repo: TradingRepository | None = None,
) -> int:
    """Cancel every open buy and sell order tracked on `bot` (all SxS rungs + legacy OIDs)."""
    candidate_oids: list[str] = []
    for slot in list(bot.active_buy_orders) + list(bot.active_sell_orders):
        if slot.exchange_order_id:
            candidate_oids.append(slot.exchange_order_id)
    if bot.active_buy_exchange_oid:
        candidate_oids.append(bot.active_buy_exchange_oid)
    if bot.active_sell_exchange_oid:
        candidate_oids.append(bot.active_sell_exchange_oid)

    try:
        prefix = bot_order_prefix(bot.bot_id)
        ex_orders = await adapter.get_open_orders(product_id=bot.product_id)
        for o in ex_orders:
            raw_pid = o.get("product_id")
            if raw_pid is not None and int(raw_pid) != bot.product_id:
                continue
            coid = str(o.get("client_order_id") or "")
            oid = str(o.get("id") or "")
            if oid and coid.startswith(prefix):
                candidate_oids.append(oid)
    except Exception:
        pass

    cancelled = await _cancel_orders_parallel(adapter, bot.product_id, candidate_oids)

    bot.active_buy_orders.clear()
    bot.active_sell_orders.clear()
    sync_primary_order_fields(bot)
    if repo is not None:
        await repo.save_bot(bot)
    return cancelled


async def sync_sliding_grid_with_exchange(
    bot: BotDocument,
    open_lots: list[PositionLot],
    repo: TradingRepository,
    adapter: ExchangeAdapter,
    product: ProductSpec,
    quote: MarketQuote,
    book: L2OrderBook | None,
    exchange_open_orders: list[dict[str, Any]],
    exch_long_qty: int,
    wallet_avail_inr: Decimal,
    now: datetime,
    allow_buys: bool = True,
    force_sell_first: bool = False,
    immediate_fill_cb: Callable[[dict[str, Any], OrderRecord], Awaitable[bool]] | None = None,
    wallet_lock: asyncio.Lock | None = None,
    fresh_wallet_cb: Callable[[], Awaitable[Decimal]] | None = None,
    allow_crossing: bool = True,
) -> dict[str, Any]:
    """
    Reconcile up to 5 Sell orders above Center C (capped by available holdings)
    and up to 5 Buy orders below Center C (capped by available INR funds & ceiling)
    against actual open orders on Delta Exchange India Live.
    """
    prefix = bot_order_prefix(bot.bot_id)
    known_oids = {
        oid
        for oid in (
            [bot.active_buy_exchange_oid, bot.active_sell_exchange_oid]
            + [s.exchange_order_id for s in bot.active_buy_orders]
            + [s.exchange_order_id for s in bot.active_sell_orders]
        )
        if oid
    }

    open_bot_buys: list[dict[str, Any]] = []
    open_bot_sells: list[dict[str, Any]] = []
    external_ro_sell_qty = 0

    for o in exchange_open_orders:
        raw_pid = o.get("product_id")
        if raw_pid is not None and int(raw_pid) != bot.product_id:
            continue
        side = str(o.get("side", "")).lower()
        coid = str(o.get("client_order_id") or "")
        oid = str(o.get("id") or "")
        unfilled = int(Decimal(str(o.get("unfilled_size") or o.get("size") or 0)))
        is_bot = coid.startswith(prefix) or (oid in known_oids)
        if is_bot:
            if side == "buy":
                open_bot_buys.append(o)
            elif side == "sell":
                open_bot_sells.append(o)
        elif side == "sell" and o.get("reduce_only"):
            is_resting_limit = str(o.get("state") or "open").lower() == "open" and not o.get("stop_price")
            if is_resting_limit:
                external_ro_sell_qty += max(0, unfilled)

    sellable_qty = max(0, exch_long_qty - external_ro_sell_qty)
    if exch_long_qty > 0 and sellable_qty == 0 and external_ro_sell_qty > 0:
        bot.last_safeguard_reason = "EXTERNAL_REDUCE_ONLY_ORDERS_LOCK_POSITION"
    elif bot.last_safeguard_reason == "EXTERNAL_REDUCE_ONLY_ORDERS_LOCK_POSITION":
        bot.last_safeguard_reason = None

    cfg = bot.strategy_config
    placed_sells = 0
    placed_buys = 0
    cancelled_orders = 0
    any_fill = False
    needs_reconcile = False
    fallback_avail_inr = wallet_avail_inr

    # ------------------------------------------------------------------
    # 1. Reconcile SELL Window (S1..S5 above C, capped by holdings)
    # ------------------------------------------------------------------
    # Attach live exchange OIDs to existing active_sell_orders first
    used_sell_oids: set[str] = set()
    for slot in bot.active_sell_orders:
        matched = _match_slot_to_open_orders(slot, open_bot_sells, used_sell_oids, product.tick_size)
        if matched:
            oid = str(matched.get("id") or "")
            used_sell_oids.add(oid)
            slot.exchange_order_id = oid
            slot.client_order_id = str(matched.get("client_order_id") or slot.client_order_id or "")
            slot.state = "open"
        else:
            slot.exchange_order_id = None
            slot.state = "pending"

    desired_sells = build_desired_sell_slots(bot, sellable_qty, product, preserve_existing=True, open_lots=open_lots)

    # Match desired sell slots to live exchange sell orders
    matched_sell_map: dict[int, dict[str, Any]] = {}
    matched_sell_oids: set[str] = set()
    for idx, slot in enumerate(desired_sells):
        m = _match_slot_to_open_orders(slot, open_bot_sells, matched_sell_oids, product.tick_size)
        if m is not None:
            oid = str(m.get("id") or "")
            matched_sell_oids.add(oid)
            matched_sell_map[idx] = m
            slot.exchange_order_id = oid
            slot.client_order_id = str(m.get("client_order_id") or slot.client_order_id or "")
            slot.state = "open"
        else:
            slot.exchange_order_id = None
            slot.client_order_id = None
            slot.state = "pending"

    # Cancel any orphaned/excess bot sell orders concurrently FIRST (e.g. removed topmost S5!)
    orphan_sell_oids = [
        str(o.get("id") or "")
        for o in open_bot_sells
        if o.get("id") and str(o.get("id") or "") not in matched_sell_oids
    ]
    cancelled_orders += await _cancel_orders_parallel(adapter, bot.product_id, orphan_sell_oids)

    # Place or edit desired sell slots
    for idx, slot in enumerate(desired_sells):
        if idx == 0 and cfg.exit_mode == "TRAILING_TP_FLOOR" and not force_sell_first:
            # S1 is held in Trailing TP Surge until callback or 2x ratchet fires
            slot.state = "pending"
            continue

        existing = matched_sell_map.get(idx)
        target_px = ceil_to_tick(slot.target_price_usd, product.tick_size)
        can_cross = quote.best_bid >= target_px
        in_band = is_within_delta_price_band(max(quote.mark_price, quote.best_bid), target_px)

        if existing is not None:
            ex_oid = str(existing.get("id") or "")
            ex_px = to_decimal(existing.get("limit_price"), ZERO)
            ex_unfilled = int(Decimal(str(existing.get("unfilled_size") or existing.get("size") or 0)))
            ex_orig_sz = int(Decimal(str(existing.get("size") or ex_unfilled or 0)))
            if ex_orig_sz != slot.size and ex_unfilled != slot.size:
                try:
                    await adapter.edit_order(ex_oid, bot.product_id, target_px, slot.size)
                    slot.target_price_usd = target_px
                    slot.state = "open"
                except Exception:
                    try:
                        await adapter.cancel_order(ex_oid, bot.product_id)
                        cancelled_orders += 1
                    except Exception:
                        pass
                    existing = None
            else:
                # Preserve existing open Delta order in place without cancelling/replacing for minor offset
                slot.target_price_usd = ex_px if ex_px > ZERO else target_px
                slot.state = "open"
                continue

        if existing is None:
            if not can_cross and not in_band:
                slot.state = "queued_band"
                continue

            # Submit exact fixed +Jump% grid target_px (never adjusted by Bid/Ask)
            can_cross_sell = (
                allow_crossing
                and idx == 0
                and (can_cross or (quote.ltp > ZERO and quote.ltp >= target_px))
            )
            post_only = False if can_cross_sell else True
            submit_px = target_px

            if not post_only:
                cross_ok, cross_reason = _can_place_crossing_order(
                    bot.bot_id, "sell", bot.center_point_usd, submit_px
                )
                if not cross_ok:
                    logger.warning("Runaway crossing sell guard blocked %s: %s", bot.bot_id, cross_reason)
                    bot.last_safeguard_reason = cross_reason
                    needs_reconcile = True
                    try:
                        await repo.log_event(
                            SystemEvent(
                                event_id=f"evt_{uuid4().hex[:10]}",
                                user_id=bot.user_id,
                                severity="CRITICAL" if "CIRCUIT_BREAKER" in (cross_reason or "") else "WARN",
                                category="RUNAWAY_ORDER_GUARD",
                                bot_id=bot.bot_id,
                                message=f"{bot.symbol}: {cross_reason}",
                                details={
                                    "center_point_usd": str(bot.center_point_usd),
                                    "target_price_usd": str(submit_px),
                                    "ltp": str(quote.ltp),
                                },
                            )
                        )
                    except Exception:
                        pass
                    break

            bot.order_nonce += 1
            coid = build_client_order_id(
                bot.bot_id,
                bot.sequence_counter + 1,
                "sell",
                suffix=f"r{slot.rung_index}_{bot.order_nonce % 1000}",
            )
            ord_rec = OrderRecord(
                client_order_id=coid,
                exchange_order_id=None,
                bot_id=bot.bot_id,
                user_id=bot.user_id,
                environment=bot.environment,
                symbol=bot.symbol,
                product_id=bot.product_id,
                side=OrderSide.SELL,
                post_only=post_only,
                reduce_only=True,
                limit_price=submit_px,
                size=slot.size,
                unfilled_size=slot.size,
                bid_at_submit=quote.best_bid,
                ask_at_submit=quote.best_ask,
                state="pending",
            )
            try:
                if not post_only:
                    _record_crossing_order(bot.bot_id, "sell", bot.center_point_usd, submit_px)
                # Persist pending OrderRecord BEFORE network call so fast WS user_trades always resolves it
                await repo.save_order(ord_rec)
                resp = await adapter.place_order(
                    product_id=bot.product_id,
                    size=slot.size,
                    side="sell",
                    limit_price=submit_px,
                    client_order_id=coid,
                    post_only=post_only,
                    reduce_only=True,
                )
                resp_state = str(resp.get("state", "")).lower()
                cancel_reason = str(resp.get("cancellation_reason") or "").lower()
                if (
                    idx == 0
                    and allow_crossing
                    and resp_state in {"cancelled", "rejected"}
                    and post_only
                    and (
                        not cancel_reason
                        or "post_only" in cancel_reason
                        or "cross" in cancel_reason
                        or "immediate" in cancel_reason
                    )
                ):
                    retry_ok, retry_reason = _can_place_crossing_order(
                        bot.bot_id, "sell", bot.center_point_usd, submit_px
                    )
                    if not retry_ok:
                        ord_rec.state = resp_state
                        await repo.save_order(ord_rec)
                        bot.last_safeguard_reason = retry_reason
                        needs_reconcile = True
                        break
                    ord_rec.state = resp_state
                    await repo.save_order(ord_rec)
                    bot.order_nonce += 1
                    coid = build_client_order_id(
                        bot.bot_id,
                        bot.sequence_counter + 1,
                        "sell",
                        suffix=f"r{slot.rung_index}_{bot.order_nonce % 1000}",
                    )
                    post_only = False
                    _record_crossing_order(bot.bot_id, "sell", bot.center_point_usd, submit_px)
                    ord_rec = OrderRecord(
                        client_order_id=coid,
                        exchange_order_id=None,
                        bot_id=bot.bot_id,
                        user_id=bot.user_id,
                        environment=bot.environment,
                        symbol=bot.symbol,
                        product_id=bot.product_id,
                        side=OrderSide.SELL,
                        post_only=False,
                        reduce_only=True,
                        limit_price=submit_px,
                        size=slot.size,
                        unfilled_size=slot.size,
                        bid_at_submit=quote.best_bid,
                        ask_at_submit=quote.best_ask,
                        state="pending",
                    )
                    await repo.save_order(ord_rec)
                    resp = await adapter.place_order(
                        product_id=bot.product_id,
                        size=slot.size,
                        side="sell",
                        limit_price=submit_px,
                        client_order_id=coid,
                        post_only=False,
                        reduce_only=True,
                    )
                    resp_state = str(resp.get("state", "")).lower()
                if resp_state in {"cancelled", "rejected"}:
                    ord_rec.state = resp_state
                    await repo.save_order(ord_rec)
                    slot.exchange_order_id = None
                    slot.client_order_id = None
                    slot.state = "pending"
                    continue

                ex_oid = str(resp.get("id") or "")
                slot.client_order_id = coid
                slot.exchange_order_id = ex_oid
                slot.target_price_usd = submit_px
                slot.state = "open"
                placed_sells += 1

                ord_rec.exchange_order_id = ex_oid
                ord_rec.state = "open"
                await repo.save_order(ord_rec)

                immediate_payload = resp.get("immediate_fill")
                is_closed_now = _is_full_immediate_fill(resp)
                if immediate_payload is None and is_closed_now:
                    immediate_payload = _synthesize_immediate_fill_from_order_resp(
                        resp, ord_rec, submit_px, post_only
                    )

                if immediate_payload is not None and immediate_fill_cb is not None:
                    bot.active_sell_orders = [s for s in desired_sells if s.exchange_order_id or s is slot]
                    sync_primary_order_fields(bot)
                    if await immediate_fill_cb(immediate_payload, ord_rec):
                        any_fill = True
                        break
                    if is_closed_now:
                        any_fill = True
                        needs_reconcile = True
                        break
                elif is_closed_now:
                    bot.active_sell_orders = [s for s in desired_sells if s.exchange_order_id or s is slot]
                    sync_primary_order_fields(bot)
                    any_fill = True
                    needs_reconcile = True
                    break
            except Exception as exc:
                err_txt = str(exc).lower()
                if "reduce" in err_txt or "exceed" in err_txt or "band" in err_txt:
                    slot.state = "queued_band"
                else:
                    logger.warning("Grid sell rung S%s error for %s: %s", slot.rung_index, bot.bot_id, exc)

    if not any_fill:
        bot.active_sell_orders = desired_sells

    # ------------------------------------------------------------------
    # 2. Reconcile BUY Window (B1..B5 below C, capped by free funds)
    # ------------------------------------------------------------------
    funds_exhausted_now = False
    if not allow_buys or bot.status in {BotStatus.PAUSED, BotStatus.STOPPED} or any_fill:
        if not allow_buys or bot.status in {BotStatus.PAUSED, BotStatus.STOPPED}:
            cancelled_orders += await _cancel_orders_parallel(
                adapter, bot.product_id, [str(o.get("id") or "") for o in open_bot_buys]
            )
            bot.active_buy_orders = []
        sync_primary_order_fields(bot)
        bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
        bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
        return {
            "placed_sells": placed_sells,
            "placed_buys": placed_buys,
            "cancelled_orders": cancelled_orders,
            "any_fill": any_fill,
            "needs_reconcile": needs_reconcile,
            "funds_exhausted": funds_exhausted_now,
            "external_ro_sell_qty": external_ro_sell_qty,
        }

    # Tag live exchange open buy orders onto current active_buy_orders before sizing budget
    used_buy_oids: set[str] = set()
    for slot in bot.active_buy_orders:
        m = _match_slot_to_open_orders(slot, open_bot_buys, used_buy_oids, product.tick_size)
        if m:
            oid = str(m.get("id") or "")
            used_buy_oids.add(oid)
            slot.exchange_order_id = oid
            slot.client_order_id = str(m.get("client_order_id") or slot.client_order_id or "")
            slot.state = "open"
        else:
            slot.exchange_order_id = None
            slot.state = "pending"

    usable_new_inr = compute_usable_inr_budget(bot, wallet_avail_inr)
    desired_buys = build_desired_buy_slots(bot, open_lots, usable_new_inr, product, preserve_existing=True)

    # Match desired_buys against open exchange buys
    matched_buy_map: dict[int, dict[str, Any]] = {}
    matched_buy_oids: set[str] = set()
    for idx, slot in enumerate(desired_buys):
        m = _match_slot_to_open_orders(slot, open_bot_buys, matched_buy_oids, product.tick_size)
        if m is not None:
            oid = str(m.get("id") or "")
            matched_buy_oids.add(oid)
            matched_buy_map[idx] = m
            slot.exchange_order_id = oid
            slot.client_order_id = str(m.get("client_order_id") or slot.client_order_id or "")
            slot.state = "open"
        else:
            slot.exchange_order_id = None
            slot.client_order_id = None
            slot.state = "pending"

    # Cancel any orphaned/excess bot buys concurrently (e.g. B_bottom trimmed on sell fill, or above ceiling)
    orphan_buy_oids = [
        str(o.get("id") or "")
        for o in open_bot_buys
        if o.get("id") and str(o.get("id") or "") not in matched_buy_oids
    ]
    cancelled_orders += await _cancel_orders_parallel(adapter, bot.product_id, orphan_buy_oids)

    # Fetch free wallet once before placing new buy rungs (instead of 5 sequential REST calls)
    has_missing_buys = any(idx not in matched_buy_map for idx in range(len(desired_buys)))
    if has_missing_buys and fresh_wallet_cb is not None:
        try:
            fallback_avail_inr = await fresh_wallet_cb()
        except Exception:
            pass

    # Place missing buy slots sequentially while respecting live wallet margin
    final_buys: list[GridOrderSlot] = []
    for idx, slot in enumerate(desired_buys):
        existing = matched_buy_map.get(idx)
        target_px = floor_to_tick(slot.target_price_usd, product.tick_size)

        if existing is not None:
            ex_oid = str(existing.get("id") or "")
            ex_unfilled = int(Decimal(str(existing.get("unfilled_size") or existing.get("size") or 0)))
            ex_orig_sz = int(Decimal(str(existing.get("size") or ex_unfilled or 0)))
            ex_px = to_decimal(existing.get("limit_price"), ZERO)
            if ex_orig_sz != slot.size and ex_unfilled != slot.size:
                try:
                    await adapter.edit_order(ex_oid, bot.product_id, target_px, slot.size)
                    slot.target_price_usd = target_px
                except Exception:
                    try:
                        await adapter.cancel_order(ex_oid, bot.product_id)
                        cancelled_orders += 1
                    except Exception:
                        pass
                    existing = None
            if existing is not None:
                # Preserve existing resting Buy order untouched inside window (no churn)
                slot.target_price_usd = ex_px if ex_px > ZERO else target_px
                slot.state = "open"
                final_buys.append(slot)
                continue

        # Run non-destructive resting safeguards (upper limit, funding freeze, max lots) without dropping rungs on candle noise
        verdict = evaluate_buy_safeguards(
            bot=bot,
            candidate_buy_price=target_px,
            planned_contracts=slot.size,
            open_lots=open_lots,
            quote=quote,
            book=book,
            product=product,
            now=now,
            is_resting_placement=True,
        )
        if not verdict.allowed:
            if verdict.reason:
                bot.last_safeguard_reason = verdict.reason
            if verdict.reason == "MAX_OPEN_LOTS_REACHED":
                break
            continue

        # Submit exact fixed -Dip% target_px so Buy rungs maintain strict configured Dip % spacing
        can_cross_buy = (
            allow_crossing
            and idx == 0
            and (
                (quote.best_ask > ZERO and quote.best_ask <= target_px)
                or (quote.ltp > ZERO and quote.ltp <= target_px)
            )
        )
        submit_buy_px = target_px
        submit_post_only = False if can_cross_buy else True

        if not submit_post_only:
            cross_ok, cross_reason = _can_place_crossing_order(
                bot.bot_id, "buy", bot.center_point_usd, target_px
            )
            if not cross_ok:
                logger.warning("Runaway crossing buy guard blocked %s: %s", bot.bot_id, cross_reason)
                bot.last_safeguard_reason = cross_reason
                needs_reconcile = True
                try:
                    await repo.log_event(
                        SystemEvent(
                            event_id=f"evt_{uuid4().hex[:10]}",
                            user_id=bot.user_id,
                            severity="CRITICAL" if "CIRCUIT_BREAKER" in (cross_reason or "") else "WARN",
                            category="RUNAWAY_ORDER_GUARD",
                            bot_id=bot.bot_id,
                            message=f"{bot.symbol}: {cross_reason}",
                            details={
                                "center_point_usd": str(bot.center_point_usd),
                                "target_price_usd": str(target_px),
                                "ltp": str(quote.ltp),
                            },
                        )
                    )
                except Exception:
                    pass
                break

        req_margin = calc_slot_margin_inr(
            submit_buy_px,
            slot.size,
            product.contract_value,
            cfg.leverage,
            bot.inr_conversion_rate,
            product.taker_commission_rate,
            cfg.gst_rate,
        )

        async def _submit_buy() -> tuple[bool, bool, bool]:
            nonlocal placed_buys, any_fill, needs_reconcile, fallback_avail_inr, submit_post_only
            usable_check = compute_usable_inr_budget(bot, fallback_avail_inr)
            if cfg.buy_until_funds_exhausted and usable_check < req_margin:
                return False, False, True

            bot.order_nonce += 1
            coid = build_client_order_id(
                bot.bot_id,
                bot.sequence_counter + 1,
                "buy",
                suffix=f"r{slot.rung_index}_{bot.order_nonce % 1000}",
            )
            ord_rec = OrderRecord(
                client_order_id=coid,
                exchange_order_id=None,
                bot_id=bot.bot_id,
                user_id=bot.user_id,
                environment=bot.environment,
                symbol=bot.symbol,
                product_id=bot.product_id,
                side=OrderSide.BUY,
                post_only=submit_post_only,
                reduce_only=False,
                limit_price=submit_buy_px,
                size=slot.size,
                unfilled_size=slot.size,
                bid_at_submit=quote.best_bid,
                ask_at_submit=quote.best_ask,
                state="pending",
            )
            try:
                if not submit_post_only:
                    _record_crossing_order(bot.bot_id, "buy", bot.center_point_usd, target_px)
                # Persist pending OrderRecord BEFORE network call so fast WS user_trades always resolves it
                await repo.save_order(ord_rec)
                resp = await adapter.place_order(
                    product_id=bot.product_id,
                    size=slot.size,
                    side="buy",
                    limit_price=submit_buy_px,
                    client_order_id=coid,
                    post_only=submit_post_only,
                    reduce_only=False,
                )
                resp_state = str(resp.get("state", "")).lower()
                cancel_reason = str(resp.get("cancellation_reason") or "").lower()
                if (
                    idx == 0
                    and allow_crossing
                    and resp_state in {"cancelled", "rejected"}
                    and submit_post_only
                    and (
                        not cancel_reason
                        or "post_only" in cancel_reason
                        or "cross" in cancel_reason
                        or "immediate" in cancel_reason
                    )
                ):
                    retry_ok, retry_reason = _can_place_crossing_order(
                        bot.bot_id, "buy", bot.center_point_usd, target_px
                    )
                    if not retry_ok:
                        ord_rec.state = resp_state
                        await repo.save_order(ord_rec)
                        bot.last_safeguard_reason = retry_reason
                        needs_reconcile = True
                        return False, False, False
                    ord_rec.state = resp_state
                    await repo.save_order(ord_rec)
                    bot.order_nonce += 1
                    coid = build_client_order_id(
                        bot.bot_id,
                        bot.sequence_counter + 1,
                        "buy",
                        suffix=f"r{slot.rung_index}_{bot.order_nonce % 1000}",
                    )
                    submit_post_only = False
                    _record_crossing_order(bot.bot_id, "buy", bot.center_point_usd, target_px)
                    ord_rec = OrderRecord(
                        client_order_id=coid,
                        exchange_order_id=None,
                        bot_id=bot.bot_id,
                        user_id=bot.user_id,
                        environment=bot.environment,
                        symbol=bot.symbol,
                        product_id=bot.product_id,
                        side=OrderSide.BUY,
                        post_only=False,
                        reduce_only=False,
                        limit_price=target_px,
                        size=slot.size,
                        unfilled_size=slot.size,
                        bid_at_submit=quote.best_bid,
                        ask_at_submit=quote.best_ask,
                        state="pending",
                    )
                    await repo.save_order(ord_rec)
                    resp = await adapter.place_order(
                        product_id=bot.product_id,
                        size=slot.size,
                        side="buy",
                        limit_price=target_px,
                        client_order_id=coid,
                        post_only=False,
                        reduce_only=False,
                    )
                    resp_state = str(resp.get("state", "")).lower()
                if resp_state in {"cancelled", "rejected"}:
                    ord_rec.state = resp_state
                    await repo.save_order(ord_rec)
                    slot.exchange_order_id = None
                    slot.client_order_id = None
                    slot.state = "pending"
                    return False, False, False

                ex_oid = str(resp.get("id") or "")
                actual_px = to_decimal(resp.get("limit_price"), submit_buy_px) or submit_buy_px
                slot.client_order_id = coid
                slot.exchange_order_id = ex_oid
                slot.target_price_usd = actual_px
                slot.state = "open"
                placed_buys += 1
                fallback_avail_inr = max(ZERO, fallback_avail_inr - req_margin)

                ord_rec.exchange_order_id = ex_oid
                ord_rec.limit_price = actual_px
                ord_rec.state = "open"
                await repo.save_order(ord_rec)

                immediate_payload = resp.get("immediate_fill")
                is_closed_now = _is_full_immediate_fill(resp)
                if immediate_payload is None and is_closed_now:
                    immediate_payload = _synthesize_immediate_fill_from_order_resp(
                        resp, ord_rec, actual_px, submit_post_only
                    )

                if immediate_payload is not None and immediate_fill_cb is not None:
                    bot.active_buy_orders = final_buys + [slot] + [
                        s for s in desired_buys[idx + 1 :] if s.exchange_order_id
                    ]
                    sync_primary_order_fields(bot)
                    if await immediate_fill_cb(immediate_payload, ord_rec):
                        any_fill = True
                        return True, True, False
                    if is_closed_now:
                        any_fill = True
                        needs_reconcile = True
                        return True, True, False
                elif is_closed_now:
                    bot.active_buy_orders = final_buys + [slot] + [
                        s for s in desired_buys[idx + 1 :] if s.exchange_order_id
                    ]
                    sync_primary_order_fields(bot)
                    any_fill = True
                    needs_reconcile = True
                    return True, True, False
                return True, False, False
            except Exception as exc:
                logger.warning("Grid buy rung B%s error for %s: %s", slot.rung_index, bot.bot_id, exc)
                return False, False, False

        if wallet_lock is not None:
            async with wallet_lock:
                ok_placed, filled_now, out_of_funds = await _submit_buy()
        else:
            ok_placed, filled_now, out_of_funds = await _submit_buy()

        if filled_now:
            break
        if ok_placed:
            final_buys.append(slot)
        else:
            if out_of_funds and len(final_buys) == 0:
                funds_exhausted_now = True
            elif not out_of_funds:
                final_buys.append(slot)
            if out_of_funds:
                break

    if not any_fill:
        bot.active_buy_orders = final_buys
        sync_primary_order_fields(bot)
        bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
        bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)

    return {
        "placed_sells": placed_sells,
        "placed_buys": placed_buys,
        "cancelled_orders": cancelled_orders,
        "any_fill": any_fill,
        "needs_reconcile": needs_reconcile,
        "funds_exhausted": funds_exhausted_now and len(bot.active_buy_orders) == 0,
        "external_ro_sell_qty": external_ro_sell_qty,
    }
