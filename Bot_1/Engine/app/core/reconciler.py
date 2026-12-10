"""Startup, reconnect, exchange position sync, and 15-second periodic reconciliation."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from app.adapters.base import ExchangeAdapter
from app.core.center_engine import (
    adopt_exchange_surplus_lots,
    apply_buy_fill,
    apply_recorded_grid_sell_fill,
    apply_sell_fill,
    apply_startup_catchup,
    compute_next_sell_price,
    recompute_exchange_position_summary,
)
from app.core.grid_sync import (
    bot_order_prefix,
    build_client_order_id,
    cancel_all_grid_orders,
    is_within_delta_price_band,
    sync_sliding_grid_with_exchange,
)
from app.db.repositories import TradingRepository
from app.models.domain import (
    BotDocument,
    BotStatus,
    ExecutionPoint,
    LotStatus,
    MarketQuote,
    OrderRecord,
    OrderSide,
    PositionLot,
    ProductSpec,
    SystemEvent,
    TradeFill,
)
from app.utils.decimal_math import ZERO, decimal_str, extract_fill_fee_gst_inr, to_decimal

logger = logging.getLogger(__name__)
_SETTLEMENT_WAIT_SINCE: dict[str, tuple[str, datetime]] = {}


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
        try:
            num = float(raw)
            if num > 1e14:
                num /= 1_000_000.0
            elif num > 1e11:
                num /= 1_000.0
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except Exception:
            return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_within_price_band(mark_or_bid: Decimal, target_sell: Decimal) -> bool:
    return is_within_delta_price_band(mark_or_bid, target_sell)


async def fetch_live_products(adapter: ExchangeAdapter) -> list[ProductSpec]:
    """Fetch product specs bypassing CDN cache when the adapter supports `use_cdn`."""
    fn = adapter.get_products
    try:
        if "use_cdn" in inspect.signature(fn).parameters:
            return await fn(use_cdn=False)  # type: ignore[call-arg]
    except Exception:
        pass
    return await fn()


async def fetch_live_ticker(adapter: ExchangeAdapter, symbol: str) -> MarketQuote:
    """Fetch live market quote bypassing CDN cache when the adapter supports `use_cdn`."""
    fn = adapter.get_ticker
    try:
        if "use_cdn" in inspect.signature(fn).parameters:
            return await fn(symbol, use_cdn=False)  # type: ignore[call-arg]
    except Exception:
        pass
    return await fn(symbol)


async def ensure_bot_contract_size_safe(
    bot: BotDocument,
    open_lots: list[PositionLot],
    repo: TradingRepository,
    adapter: ExchangeAdapter,
    product: ProductSpec | None,
    now: datetime,
) -> bool:
    """
    Detect if Delta Exchange revised `contract_value` for this bot's product.
    Returns True if contract_value changed and the bot was halted cleanly (`CONTRACT_SIZE_HALTED`).
    """
    if product is None or product.contract_value <= ZERO:
        return False

    if bot.contract_value is None or bot.contract_value <= ZERO:
        lot_cv = next(
            (l.contract_value for l in open_lots if l.remaining_contracts > 0 and l.contract_value > ZERO),
            None,
        )
        baseline = lot_cv if lot_cv is not None else product.contract_value
        bot.contract_value = baseline
        if baseline == product.contract_value:
            await repo.save_bot(bot)
            return False

    if bot.contract_value == product.contract_value:
        return False

    old_cv_str = decimal_str(bot.contract_value)
    new_cv_str = decimal_str(product.contract_value)
    reason = (
        f"CONTRACT_SIZE_CHANGED (old={old_cv_str}, new={new_cv_str}) "
        "- Edit lot quantity in Live Rules & Restart"
    )
    if (
        bot.status != BotStatus.CONTRACT_SIZE_HALTED
        or bot.last_safeguard_reason != reason
        or bot.active_buy_orders
        or bot.active_sell_orders
    ):
        try:
            await cancel_all_grid_orders(bot, adapter, repo=None)
        except Exception as exc:
            logger.warning("Contract size halt cancel error for %s: %s", bot.bot_id, exc)
        bot.status = BotStatus.CONTRACT_SIZE_HALTED
        bot.last_safeguard_reason = reason
        bot.next_buy_price_usd = None
        bot.next_sell_price_usd = None
        bot.updated_at = now
        await repo.save_bot(bot)
        await repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                user_id=bot.user_id,
                severity="CRITICAL",
                category="CONTRACT_SIZE_HALTED",
                bot_id=bot.bot_id,
                message=(
                    f"{bot.symbol} contract size changed on Delta Exchange "
                    f"({old_cv_str} -> {new_cv_str}). Cancelled active orders and halted bot cleanly."
                ),
                details={"old_contract_value": old_cv_str, "new_contract_value": new_cv_str},
            )
        )
    return True


async def acknowledge_contract_size_change(
    bot: BotDocument,
    open_lots: list[PositionLot],
    repo: TradingRepository,
    product: ProductSpec | None,
    now: datetime,
) -> None:
    """Update bot & open lot contract_value baseline cleanly and clear CONTRACT_SIZE_CHANGED notice."""
    if product is not None and product.contract_value > ZERO and bot.contract_value != product.contract_value:
        bot.contract_value = product.contract_value
        for lot in open_lots:
            if lot.remaining_contracts > 0 and lot.contract_value != product.contract_value:
                lot.contract_value = product.contract_value
                lot.updated_at = now
                await repo.save_lot(lot)
    if (bot.last_safeguard_reason or "").startswith("CONTRACT_SIZE_CHANGED"):
        bot.last_safeguard_reason = None


async def reconcile_bot_with_exchange(
    bot: BotDocument,
    repo: TradingRepository,
    adapter: ExchangeAdapter,
    product: ProductSpec,
    run_startup_catchup: bool = False,
    place_orders: bool = True,
) -> dict:
    """
    Reconcile active Bot state & Redis operational mirrors against Delta Exchange India Live:
    1) Apply any missed bot fills idempotently (ignoring pre-bot history).
    2) Verify/recover stale active buy or disappeared exit orders.
    3) Synchronize BOTH directions with real exchange holdings (`exch_qty > local_qty` adopts surplus;
       `exch_qty < local_qty` trims closed contracts cleanly without locking the bot).
    4) Maintain/restore active `reduce_only` sell order(s) respecting manual order capacity & price bands.
    5) Run Startup Catch-Up when restarting/reconnecting.
    """
    now = datetime.now(timezone.utc)
    open_lots, fills, raw_open_orders, exchange_pos, quote = await asyncio.gather(
        repo.list_lots(bot.bot_id, only_open=True),
        adapter.get_fills(product_id=bot.product_id, page_size=100),
        adapter.get_open_orders(product_id=bot.product_id),
        adapter.get_position(product_id=bot.product_id),
        fetch_live_ticker(adapter, bot.symbol),
    )
    if await ensure_bot_contract_size_safe(bot, open_lots, repo, adapter, product, now):
        return {"bot_id": bot.bot_id, "contract_size_halted": True, "reason": bot.last_safeguard_reason}
    if bot.status == BotStatus.CONTRACT_SIZE_HALTED:
        return {"bot_id": bot.bot_id, "contract_size_halted": True, "reason": bot.last_safeguard_reason}
    exchange_open_orders = [
        o
        for o in raw_open_orders
        if o.get("product_id") is None or int(o["product_id"]) == bot.product_id
    ]

    prefix = bot_order_prefix(bot.bot_id)
    known_exch_oids: set[str] = {
        oid
        for oid in (
            [bot.active_buy_exchange_oid, bot.active_sell_exchange_oid]
            + [s.exchange_order_id for s in bot.active_buy_orders]
            + [s.exchange_order_id for s in bot.active_sell_orders]
            + [l.entry_order_id for l in open_lots]
            + [l.exit_order_id for l in open_lots]
        )
        if oid
    }

    # 1. Process missed bot fills idempotently (never replay historical fills prior to bot creation)
    missed_fills_applied = 0
    bot_cutoff = bot.created_at - timedelta(seconds=10)
    epoch_floor = datetime.min.replace(tzinfo=timezone.utc)
    def _fill_chrono_key(x: dict[str, Any]) -> tuple[datetime, int, Decimal]:
        dt = _parse_iso_dt(x.get("ts") or x.get("created_at")) or epoch_floor
        side_x = str(x.get("side") or "").lower()
        px_x = to_decimal(x.get("price"), ZERO)
        # If multiple resting rungs fill in the exact same timestamp during a multi-x sweep,
        # buys sweep top-down (-px) and sells sweep bottom-up (+px) so C finishes at the furthest rung.
        return (dt, 0 if side_x == "buy" else 1, -px_x if side_x == "buy" else px_x)

    for f in sorted(fills, key=_fill_chrono_key):
        fid = str(f.get("fill_id") or f.get("id") or "")
        if not fid:
            continue
        fill_dt = _parse_iso_dt(f.get("ts") or f.get("created_at"))
        if fill_dt is not None and fill_dt < bot_cutoff:
            continue

        meta = f.get("meta_data") if isinstance(f.get("meta_data"), dict) else {}
        coid = str(f.get("client_order_id") or meta.get("client_order_id") or "")
        ex_oid = str(f.get("order_id") or "")
        # Look up persisted OrderRecord BEFORE ownership check because real Delta REST `/v2/fills`
        # omits `client_order_id` and immediate fills may not be in `bot.active_*_orders`.
        ord_rec = (
            (await repo.get_order_by_client_id(coid, user_id=bot.user_id) if coid else None)
            or (await repo.get_order_by_exchange_id(ex_oid, user_id=bot.user_id) if ex_oid else None)
        )
        belongs_to_bot = (
            coid.startswith(prefix)
            or (ex_oid and ex_oid in known_exch_oids)
            or (ord_rec is not None and ord_rec.bot_id == bot.bot_id)
        )
        if not belongs_to_bot:
            continue
        if not coid and ord_rec is not None and ord_rec.client_order_id:
            coid = ord_rec.client_order_id
        if ord_rec is not None and ord_rec.state == "closed" and ord_rec.unfilled_size == 0:
            continue

        side = str(f.get("side", "")).lower()
        size = int(Decimal(str(f.get("size", 0))))
        price = to_decimal(f.get("price"))
        if size <= 0 or price <= ZERO or side not in {"buy", "sell"}:
            continue

        fee_inr, gst_inr = extract_fill_fee_gst_inr(
            f, inr_rate=bot.inr_conversion_rate, gst_rate=bot.strategy_config.gst_rate
        )
        trade = TradeFill(
            fill_id=fid,
            bot_id=bot.bot_id,
            user_id=bot.user_id,
            client_order_id=coid or None,
            exchange_order_id=ex_oid,
            environment=bot.environment,
            symbol=bot.symbol,
            side=OrderSide(side),
            price_usd=price,
            size=size,
            role="maker" if str(f.get("role", "maker")).lower() == "maker" else "taker",
            fee_inr=fee_inr,
            gst_inr=gst_inr,
        )
        is_new = await repo.record_trade_if_new(trade)
        if not is_new:
            continue

        missed_fills_applied += 1
        is_partial = False
        if ord_rec:
            ord_rec.unfilled_size = max(0, ord_rec.unfilled_size - size)
            is_partial = ord_rec.unfilled_size > 0
            ord_rec.state = "open" if is_partial else "closed"
            await repo.save_order(ord_rec)

        if side == "buy":
            lot, ep = apply_buy_fill(
                bot, open_lots, price, size, fee_inr, gst_inr, product, quote, ex_oid, coid or None, now, is_partial=is_partial
            )
            await repo.save_lot(lot)
            await repo.add_execution_point(ep)
        elif bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID":
            mod_lots, ep = apply_recorded_grid_sell_fill(
                bot,
                open_lots,
                price,
                size,
                fee_inr,
                gst_inr,
                product,
                now,
                is_partial=is_partial,
                order_id=ex_oid,
                client_order_id=coid or None,
            )
            for l in mod_lots:
                await repo.save_lot(l)
            await repo.add_execution_point(ep)
            await repo.add_pnl_entry(
                {
                    "event_id": f"pnl_{uuid4().hex[:10]}",
                    "bot_id": bot.bot_id,
                    "user_id": bot.user_id,
                    "lot_id": ep.lot_id,
                    "environment": bot.environment.value,
                    "symbol": bot.symbol,
                    "event_type": "LOT_PROFIT_CLOSE",
                    "net_amount_inr": ep.net_pnl_inr or ZERO,
                    "fee_inr": fee_inr,
                    "gst_inr": gst_inr,
                }
            )
        else:
            matched_lot = next(
                (
                    l
                    for l in open_lots
                    if l.remaining_contracts > 0 and ((coid and l.exit_client_oid == coid) or (ex_oid and l.exit_order_id == ex_oid))
                ),
                None,
            )
            if matched_lot is None:
                active_candidates = [l for l in open_lots if l.remaining_contracts > 0]
                if active_candidates:
                    matched_lot = sorted(active_candidates, key=lambda l: l.target_sell_price_usd)[0]
            if matched_lot is not None:
                ep = apply_sell_fill(bot, open_lots, matched_lot, price, size, fee_inr, gst_inr, product, now)
                await repo.save_lot(matched_lot)
                await repo.add_execution_point(ep)
                await repo.add_pnl_entry(
                    {
                        "event_id": f"pnl_{uuid4().hex[:10]}",
                        "bot_id": bot.bot_id,
                        "user_id": bot.user_id,
                        "lot_id": matched_lot.lot_id,
                        "environment": bot.environment.value,
                        "symbol": bot.symbol,
                        "event_type": "LOT_PROFIT_CLOSE",
                        "net_amount_inr": ep.net_pnl_inr or ZERO,
                        "fee_inr": fee_inr,
                        "gst_inr": gst_inr,
                    }
                )

    open_coids = {str(o.get("client_order_id") or ""): o for o in exchange_open_orders if o.get("client_order_id")}
    open_oids = {str(o.get("id") or ""): o for o in exchange_open_orders if o.get("id")}

    # Clear stale active_buy references if no longer live on exchange
    if bot.active_buy_exchange_oid and bot.active_buy_exchange_oid not in open_oids:
        if not bot.active_buy_client_oid or bot.active_buy_client_oid not in open_coids:
            bot.active_buy_exchange_oid = None
            bot.active_buy_client_oid = None
            bot.active_buy_order_price_usd = None

    # Clear stale active_sell references in RECORDED_POINT_GRID if no longer live on exchange
    if bot.active_sell_exchange_oid:
        sell_still_open = bot.active_sell_exchange_oid in open_oids or (
            bot.active_sell_client_oid and bot.active_sell_client_oid in open_coids
        )
        if not sell_still_open:
            bot.active_sell_exchange_oid = None
            bot.active_sell_client_oid = None
            bot.active_sell_order_price_usd = None
            bot.active_sell_order_size = 0
        elif (
            run_startup_catchup
            and bot.strategy_config.exit_mode == "TRAILING_TP_FLOOR"
            and bot.active_sell_client_oid
            and bot.active_sell_client_oid.endswith("_s7")
            and (bot.next_sell_price_usd is None or quote.best_bid < bot.next_sell_price_usd)
        ):
            try:
                await adapter.cancel_order(bot.active_sell_exchange_oid, bot.product_id)
            except Exception:
                pass
            bot.active_sell_exchange_oid = None
            bot.active_sell_client_oid = None
            bot.active_sell_order_price_usd = None
            bot.active_sell_order_size = 0

    # Restore PROFIT_FLOOR_LOTS exit orders whose exchange order disappeared
    if bot.strategy_config.strategy_mode != "RECORDED_POINT_GRID":
        for lot in open_lots:
            if lot.remaining_contracts <= 0 or lot.status != LotStatus.EXIT_PLACED:
                continue
            still_open = (lot.exit_order_id and lot.exit_order_id in open_oids) or (
                lot.exit_client_oid and lot.exit_client_oid in open_coids
            )
            if not still_open:
                ex_ord = None
                if lot.exit_client_oid:
                    try:
                        ex_ord = await adapter.get_order_by_client_id(lot.exit_client_oid)
                    except Exception:
                        ex_ord = None
                if not ex_ord or str(ex_ord.get("state", "")).lower() in {"cancelled", "rejected"}:
                    lot.exit_order_id = None
                    lot.exit_client_oid = None
                    lot.status = LotStatus.OPEN_ACTIVE
                    await repo.save_lot(lot)
            elif (
                run_startup_catchup
                and bot.strategy_config.exit_mode == "TRAILING_TP_FLOOR"
                and lot.exit_client_oid
                and lot.exit_client_oid.endswith("_s7")
                and quote.best_bid < lot.target_sell_price_usd
            ):
                try:
                    if lot.exit_order_id:
                        await adapter.cancel_order(lot.exit_order_id, bot.product_id)
                except Exception:
                    pass
                lot.exit_order_id = None
                lot.exit_client_oid = None
                lot.status = LotStatus.OPEN_ACTIVE
                await repo.save_lot(lot)

    # 2. Bidirectional Exchange Position Sync (adopts existing/manual longs & syncs manual closes)
    exch_qty_raw = int(Decimal(str(exchange_pos.get("size", 0)))) if exchange_pos else 0
    exch_long_qty = max(0, exch_qty_raw)
    local_qty = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
    adopted_contracts = 0
    mismatch_detected = False

    if exch_long_qty > local_qty:
        # Before assuming surplus is an external manual buy (which would NOT update Center C),
        # check whether any disappeared bot buy order actually filled while `/v2/fills` lagged.
        if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID":
            missing_buy_slots = [
                s
                for s in bot.active_buy_orders
                if s.client_order_id
                and s.client_order_id not in open_coids
                and (not s.exchange_order_id or s.exchange_order_id not in open_oids)
            ]
            for bslot in missing_buy_slots:
                coid = bslot.client_order_id
                if not coid:
                    continue
                rec = await repo.get_order_by_client_id(coid, user_id=bot.user_id)
                if rec is not None and rec.state == "closed" and rec.unfilled_size == 0:
                    continue
                try:
                    ex_ord = await adapter.get_order_by_client_id(coid)
                except Exception:
                    ex_ord = None
                if ex_ord and str(ex_ord.get("state", "")).lower() in {"filled", "closed"}:
                    filled_sz = max(
                        0,
                        int(Decimal(str(ex_ord.get("size") or bslot.size or 0)))
                        - int(Decimal(str(ex_ord.get("unfilled_size") or 0))),
                    )
                    fill_px = to_decimal(ex_ord.get("average_fill_price"), ZERO) or to_decimal(
                        ex_ord.get("limit_price"), bslot.target_price_usd
                    )
                    if filled_sz > 0 and fill_px > ZERO:
                        ex_oid = str(ex_ord.get("id") or bslot.exchange_order_id or "")
                        synth_fid = f"ordfill_{ex_oid or coid}"
                        role_str = "maker" if bool(ex_ord.get("post_only", True)) else "taker"
                        is_new = await repo.record_trade_if_new(
                            TradeFill(
                                fill_id=synth_fid,
                                bot_id=bot.bot_id,
                                user_id=bot.user_id,
                                client_order_id=coid,
                                exchange_order_id=ex_oid,
                                environment=bot.environment,
                                symbol=bot.symbol,
                                side=OrderSide.BUY,
                                price_usd=fill_px,
                                size=filled_sz,
                                role=role_str,
                                fee_inr=ZERO,
                                gst_inr=ZERO,
                            )
                        )
                        if is_new:
                            if rec is not None:
                                rec.exchange_order_id = ex_oid or rec.exchange_order_id
                                rec.unfilled_size = 0
                                rec.state = "closed"
                                await repo.save_order(rec)
                            lot, ep = apply_buy_fill(
                                bot, open_lots, fill_px, filled_sz, ZERO, ZERO, product, quote, ex_oid, coid, now
                            )
                            await repo.save_lot(lot)
                            await repo.add_execution_point(ep)
                            missed_fills_applied += 1
                            local_qty = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)

    if exch_long_qty > local_qty:
        _SETTLEMENT_WAIT_SINCE.pop(bot.bot_id, None)
        surplus = exch_long_qty - local_qty
        exch_entry = to_decimal(exchange_pos.get("entry_price") if exchange_pos else None, quote.ltp)
        adopted_lots, adopt_ep = adopt_exchange_surplus_lots(
            bot=bot,
            open_lots=open_lots,
            surplus_contracts=surplus,
            exchange_entry_price_usd=exch_entry,
            quote=quote,
            product=product,
            now=now,
        )
        for lot in adopted_lots:
            await repo.save_lot(lot)
        if adopt_ep is not None:
            await repo.add_execution_point(adopt_ep)
        adopted_contracts = surplus
        await repo.log_event(
            SystemEvent(
                event_id=f"evt_{uuid4().hex[:10]}",
                severity="INFO",
                category="POSITION_SYNC",
                bot_id=bot.bot_id,
                message=f"Adopted {surplus} existing exchange contracts into {len(adopted_lots)} tracked lots.",
                details={
                    "exchange_qty": exch_long_qty,
                    "prev_local_qty": local_qty,
                    "entry_price_usd": str(exch_entry),
                },
            )
        )
    elif exch_long_qty < local_qty:
        # Briefly wait (<=4s) only for a genuinely fresh unfilled/unsettled sell before syncing deficit down
        settled_coids_to_prune: set[str] = set()
        if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID":
            missing_sell_coids = [
                s.client_order_id
                for s in bot.active_sell_orders
                if s.state == "open"
                and s.client_order_id
                and s.client_order_id not in open_coids
                and (not s.exchange_order_id or s.exchange_order_id not in open_oids)
            ]
            for coid in missing_sell_coids:
                rec = await repo.get_order_by_client_id(coid, user_id=bot.user_id)
                if rec is not None and rec.state == "closed":
                    settled_coids_to_prune.add(coid)
                    continue
                try:
                    ex_ord = await adapter.get_order_by_client_id(coid)
                    if ex_ord and str(ex_ord.get("state", "")).lower() in {"filled", "closed"}:
                        wait_entry = _SETTLEMENT_WAIT_SINCE.get(bot.bot_id)
                        if wait_entry is None or wait_entry[0] != coid:
                            _SETTLEMENT_WAIT_SINCE[bot.bot_id] = (coid, now)
                            return {
                                "bot_id": bot.bot_id,
                                "missed_fills_applied": missed_fills_applied,
                                "adopted_contracts": adopted_contracts,
                                "restored_sells": 0,
                                "mismatch_detected": False,
                                "catchup_promoted": False,
                                "status": "waiting_fill_settlement",
                                "reconciled_at": now.isoformat(),
                            }
                        if (now - wait_entry[1]).total_seconds() < 2.0:
                            return {
                                "bot_id": bot.bot_id,
                                "missed_fills_applied": missed_fills_applied,
                                "adopted_contracts": adopted_contracts,
                                "restored_sells": 0,
                                "mismatch_detected": False,
                                "catchup_promoted": False,
                                "status": "waiting_fill_settlement",
                                "reconciled_at": now.isoformat(),
                            }
                        # Real Delta returned average_fill_price on a filled bot sell whose /v2/fills lagged ->
                        # settle via apply_recorded_grid_sell_fill so Center C moves cleanly instead of freezing.
                        if ex_ord.get("average_fill_price") is not None:
                            filled_sz = max(
                                0,
                                int(Decimal(str(ex_ord.get("size") or 0)))
                                - int(Decimal(str(ex_ord.get("unfilled_size") or 0))),
                            )
                            fill_px = to_decimal(ex_ord.get("average_fill_price"), ZERO)
                            if filled_sz > 0 and fill_px > ZERO:
                                ex_oid = str(ex_ord.get("id") or "")
                                synth_fid = f"ordfill_{ex_oid or coid}"
                                role_str = "maker" if bool(ex_ord.get("post_only", True)) else "taker"
                                is_new = await repo.record_trade_if_new(
                                    TradeFill(
                                        fill_id=synth_fid,
                                        bot_id=bot.bot_id,
                                        user_id=bot.user_id,
                                        client_order_id=coid,
                                        exchange_order_id=ex_oid,
                                        environment=bot.environment,
                                        symbol=bot.symbol,
                                        side=OrderSide.SELL,
                                        price_usd=fill_px,
                                        size=filled_sz,
                                        role=role_str,
                                        fee_inr=ZERO,
                                        gst_inr=ZERO,
                                    )
                                )
                                if is_new:
                                    if rec is not None:
                                        rec.exchange_order_id = ex_oid or rec.exchange_order_id
                                        rec.unfilled_size = 0
                                        rec.state = "closed"
                                        await repo.save_order(rec)
                                    mod_lots, ep = apply_recorded_grid_sell_fill(
                                        bot, open_lots, fill_px, filled_sz, ZERO, ZERO, product, now,
                                        order_id=ex_oid, client_order_id=coid,
                                    )
                                    for l in mod_lots:
                                        await repo.save_lot(l)
                                    await repo.add_execution_point(ep)
                                    await repo.add_pnl_entry(
                                        {
                                            "event_id": f"pnl_{uuid4().hex[:10]}",
                                            "bot_id": bot.bot_id,
                                            "user_id": bot.user_id,
                                            "lot_id": ep.lot_id,
                                            "environment": bot.environment.value,
                                            "symbol": bot.symbol,
                                            "event_type": "LOT_PROFIT_CLOSE",
                                            "net_amount_inr": ep.net_pnl_inr or ZERO,
                                            "fee_inr": ZERO,
                                            "gst_inr": ZERO,
                                        }
                                    )
                                    missed_fills_applied += 1
                                    local_qty = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
                        settled_coids_to_prune.add(coid)
                except Exception:
                    pass

        _SETTLEMENT_WAIT_SINCE.pop(bot.bot_id, None)
        if settled_coids_to_prune:
            bot.active_sell_orders = [
                s for s in bot.active_sell_orders if s.client_order_id not in settled_coids_to_prune
            ]
        if exch_long_qty < local_qty:
            mismatch_detected = True
            deficit = local_qty - exch_long_qty
            for lot in sorted((l for l in open_lots if l.remaining_contracts > 0), key=lambda x: x.sequence_no, reverse=True):
                if deficit <= 0:
                    break
                reduce_by = min(deficit, lot.remaining_contracts)
                lot.remaining_contracts -= reduce_by
                deficit -= reduce_by
                if lot.remaining_contracts == 0:
                    if lot.exit_order_id and (lot.exit_order_id in open_oids or (lot.exit_client_oid or "") in open_coids):
                        try:
                            await adapter.cancel_order(lot.exit_order_id, bot.product_id)
                        except Exception:
                            pass
                    lot.exit_order_id = None
                    lot.exit_client_oid = None
                    lot.status = LotStatus.MANUAL_CLOSED
                    lot.closed_at = now
                    lot.chart_line["visible"] = False
                await repo.save_lot(lot)

            if exch_long_qty == 0 and bot.active_sell_exchange_oid:
                try:
                    await adapter.cancel_order(bot.active_sell_exchange_oid, bot.product_id)
                except Exception:
                    pass
                bot.active_sell_exchange_oid = None
                bot.active_sell_client_oid = None
                bot.active_sell_order_price_usd = None
                bot.active_sell_order_size = 0

            if bot.status not in {BotStatus.PAUSED, BotStatus.STOPPED}:
                bot.status = BotStatus.ARMED_FLAT if exch_long_qty == 0 else BotStatus.HOLDING_ACTIVE
            bot.last_safeguard_reason = f"EXTERNAL_CLOSE_SYNCED (exch={exch_long_qty}, prev_local={local_qty})"
            await repo.add_execution_point(
                ExecutionPoint(
                    event_id=f"exec_{uuid4().hex[:10]}",
                    bot_id=bot.bot_id,
                    user_id=bot.user_id,
                    action="EXTERNAL_SYNC",
                    contracts_delta=-(local_qty - exch_long_qty),
                    net_contracts_after=exch_long_qty,
                    execution_price_usd=quote.ltp,
                    prev_center_usd=bot.center_point_usd,
                    new_center_usd=bot.center_point_usd,
                    executed_at=now,
                )
            )
            await repo.log_event(
                SystemEvent(
                    event_id=f"evt_{uuid4().hex[:10]}",
                    user_id=bot.user_id,
                    severity="WARN",
                    category="RECONCILIATION",
                    bot_id=bot.bot_id,
                    message=bot.last_safeguard_reason,
                    details={"exchange_qty": exch_long_qty, "local_qty": local_qty},
                )
            )
    else:
        _SETTLEMENT_WAIT_SINCE.pop(bot.bot_id, None)

    # Clear legacy cooldown or removed funding-freeze state automatically
    if bot.status in {BotStatus.COOLDOWN_VELOCITY, BotStatus.FUNDING_FREEZE}:
        bot.cooldown_until = None
        bot.status = BotStatus.HOLDING_ACTIVE if exch_long_qty > 0 else BotStatus.ARMED_FLAT
    if bot.last_safeguard_reason == "EXTREME_POSITIVE_FUNDING_FREEZE":
        bot.last_safeguard_reason = None

    # 3. Synchronize Open Orders Window (5x5 Sliding Grid)
    restored_sells = 0
    if place_orders and bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID" and bot.status not in {BotStatus.STOPPED, BotStatus.WAITING_TRIGGER}:
        try:
            avail_inr, _ = await adapter.get_wallet_balance_inr()
        except Exception:
            avail_inr = bot.margin_state_inr.wallet_available_inr
        bot.margin_state_inr.wallet_available_inr = avail_inr
        above_ceiling = bot.max_buy_price_usd is not None and quote.ltp > bot.max_buy_price_usd
        allow_buys = (
            bot.status not in {BotStatus.PAUSED, BotStatus.STOPPED, BotStatus.WAITING_TRIGGER}
            and not above_ceiling
        )
        grid_res = await sync_sliding_grid_with_exchange(
            bot=bot,
            open_lots=open_lots,
            repo=repo,
            adapter=adapter,
            product=product,
            quote=quote,
            book=None,
            exchange_open_orders=exchange_open_orders,
            exch_long_qty=exch_long_qty,
            wallet_avail_inr=avail_inr,
            now=now,
            allow_buys=allow_buys,
            force_sell_first=False,
            allow_crossing=False,
        )
        restored_sells = grid_res["placed_sells"]
        bot.margin_state_inr.funds_exhausted = grid_res["funds_exhausted"]
        if bot.status != BotStatus.PAUSED:
            if above_ceiling:
                bot.status = BotStatus.UPPER_LIMIT_SELL_ONLY
            elif grid_res["funds_exhausted"]:
                bot.status = BotStatus.FUNDS_EXHAUSTED_HOLDING
            elif exch_long_qty > 0:
                bot.status = BotStatus.HOLDING_ACTIVE
            else:
                bot.status = BotStatus.ARMED_FLAT
    elif place_orders and bot.strategy_config.exit_mode == "FIXED_LIMIT_BOOK" and exch_long_qty > 0:
        our_ro_qty = 0
        external_ro_qty = 0
        for o in exchange_open_orders:
            if str(o.get("side", "")).lower() == "sell" and o.get("reduce_only"):
                sz = int(Decimal(str(o.get("unfilled_size") or o.get("size") or 0)))
                o_coid = str(o.get("client_order_id") or "")
                if o_coid.startswith(prefix) or str(o.get("id") or "") == bot.active_sell_exchange_oid:
                    our_ro_qty += sz
                elif str(o.get("state") or "open").lower() == "open" and not o.get("stop_price"):
                    external_ro_qty += sz
        remaining_ro_capacity = max(0, exch_long_qty - our_ro_qty - external_ro_qty)
        if remaining_ro_capacity > 0 and bot.last_safeguard_reason == "EXTERNAL_REDUCE_ONLY_ORDERS_LOCK_POSITION":
            bot.last_safeguard_reason = None

        if True:
            for lot in sorted((l for l in open_lots if l.remaining_contracts > 0), key=lambda l: l.target_sell_price_usd):
                if remaining_ro_capacity <= 0:
                    break
                if (lot.exit_client_oid and lot.exit_client_oid in open_coids) or (
                    lot.exit_order_id and lot.exit_order_id in open_oids
                ):
                    continue
                if lot.remaining_contracts > remaining_ro_capacity:
                    continue
                if lot.status not in {LotStatus.OPEN_ACTIVE, LotStatus.WAIT_BAND_ARMED}:
                    continue
                if not _is_within_price_band(max(quote.mark_price, quote.best_bid), lot.target_sell_price_usd):
                    if lot.status != LotStatus.WAIT_BAND_ARMED:
                        lot.status = LotStatus.WAIT_BAND_ARMED
                        await repo.save_lot(lot)
                    continue

                coid = lot.exit_client_oid or build_client_order_id(bot.bot_id, lot.sequence_no, "sell")
                try:
                    resp = await adapter.place_order(
                        product_id=bot.product_id,
                        size=lot.remaining_contracts,
                        side="sell",
                        limit_price=lot.target_sell_price_usd,
                        client_order_id=coid,
                        post_only=False,
                        reduce_only=True,
                    )
                    lot.exit_client_oid = coid
                    lot.exit_order_id = str(resp.get("id") or "")
                    lot.status = LotStatus.EXIT_PLACED
                    remaining_ro_capacity -= lot.remaining_contracts
                    await repo.save_lot(lot)
                    await repo.save_order(
                        OrderRecord(
                            client_order_id=coid,
                            exchange_order_id=lot.exit_order_id,
                            bot_id=bot.bot_id,
                            user_id=bot.user_id,
                            lot_id=lot.lot_id,
                            environment=bot.environment,
                            symbol=bot.symbol,
                            product_id=bot.product_id,
                            side=OrderSide.SELL,
                            reduce_only=True,
                            limit_price=lot.target_sell_price_usd,
                            size=lot.remaining_contracts,
                            unfilled_size=lot.remaining_contracts,
                            state="open",
                        )
                    )
                    restored_sells += 1
                except Exception as exc:
                    err_txt = str(exc).lower()
                    if "band" in err_txt or "price" in err_txt or "reduce" in err_txt:
                        lot.status = LotStatus.WAIT_BAND_ARMED
                        await repo.save_lot(lot)

    # 4. Run Startup Catch-Up if recovering after downtime
    catchup_promoted = False
    if place_orders and run_startup_catchup and bot.status not in {BotStatus.PAUSED, BotStatus.STOPPED}:
        sell_actions, catchup_evt = apply_startup_catchup(bot, open_lots, quote, None, product, now)
        for sa in sell_actions:
            lot = next((l for l in open_lots if l.lot_id == sa.lot_id), None)
            if lot and lot.remaining_contracts > 0:
                if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID" and bot.active_sell_exchange_oid:
                    try:
                        await adapter.cancel_order(bot.active_sell_exchange_oid, bot.product_id)
                    except Exception:
                        pass
                    bot.active_sell_exchange_oid = None
                elif lot.exit_order_id and (
                    lot.exit_order_id in open_oids or (lot.exit_client_oid or "") in open_coids
                ):
                    try:
                        await adapter.cancel_order(lot.exit_order_id, bot.product_id)
                    except Exception:
                        pass

                coid = build_client_order_id(bot.bot_id, lot.sequence_no, "sell", retry=9)
                try:
                    resp = await adapter.place_order(
                        product_id=bot.product_id,
                        size=sa.contracts,
                        side="sell",
                        limit_price=sa.decision.limit_price,
                        client_order_id=coid,
                        post_only=False,
                        reduce_only=True,
                    )
                    ex_id = str(resp.get("id") or "")
                    if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID":
                        bot.active_sell_client_oid = coid
                        bot.active_sell_exchange_oid = ex_id
                        bot.active_sell_order_price_usd = sa.decision.limit_price
                        bot.active_sell_order_size = sa.contracts
                    else:
                        lot.exit_client_oid = coid
                        lot.exit_order_id = ex_id
                        lot.status = LotStatus.EXIT_PLACED
                        await repo.save_lot(lot)

                    await repo.save_order(
                        OrderRecord(
                            client_order_id=coid,
                            exchange_order_id=ex_id,
                            bot_id=bot.bot_id,
                            user_id=bot.user_id,
                            lot_id=None if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID" else lot.lot_id,
                            environment=bot.environment,
                            symbol=bot.symbol,
                            product_id=bot.product_id,
                            side=OrderSide.SELL,
                            reduce_only=True,
                            limit_price=sa.decision.limit_price,
                            size=sa.contracts,
                            unfilled_size=sa.contracts,
                            state="open",
                        )
                    )
                    if resp.get("immediate_fill"):
                        f = resp["immediate_fill"]
                        fee_i, gst_i = extract_fill_fee_gst_inr(
                            f, inr_rate=bot.inr_conversion_rate, gst_rate=bot.strategy_config.gst_rate
                        )
                        if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID":
                            mod_lots, ep = apply_recorded_grid_sell_fill(
                                bot, open_lots, to_decimal(f["price"]), int(f["size"]), fee_i, gst_i, product, now
                            )
                            for ml in mod_lots:
                                await repo.save_lot(ml)
                        else:
                            ep = apply_sell_fill(
                                bot, open_lots, lot, to_decimal(f["price"]), int(f["size"]),
                                fee_i, gst_i, product, now
                            )
                            await repo.save_lot(lot)
                        await repo.add_execution_point(ep)
                except Exception as exc:
                    logger.warning("Startup catchup sell failed for %s: %s", lot.lot_id, exc)
        if catchup_evt is not None:
            catchup_promoted = True
            await repo.add_execution_point(catchup_evt)

    recompute_exchange_position_summary(bot, open_lots, product)
    bot.last_reconciled_at = now
    await repo.save_bot(bot)

    return {
        "bot_id": bot.bot_id,
        "missed_fills_applied": missed_fills_applied,
        "adopted_contracts": adopted_contracts,
        "restored_sells": restored_sells,
        "mismatch_detected": mismatch_detected,
        "catchup_promoted": catchup_promoted,
        "reconciled_at": now.isoformat(),
    }
