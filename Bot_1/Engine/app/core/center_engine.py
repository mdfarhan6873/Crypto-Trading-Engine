"""Deterministic Dynamic Center-Point (Record Price) Long Futures State Machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from app.core.quote_selector import QuoteDecision, select_buy_quote, select_sell_quote
from app.core.safeguards import SafeguardVerdict, evaluate_buy_safeguards
from app.models.domain import (
    BotDocument,
    BotStatus,
    ExecutionPoint,
    GridOrderSlot,
    L2OrderBook,
    LotStatus,
    MarketQuote,
    OrderSide,
    PositionLot,
    ProductSpec,
)
from app.utils.decimal_math import (
    ONE,
    ZERO,
    calc_estimated_liquidation_price,
    calc_lot_net_pnl_inr,
    calc_order_contracts,
    calc_slot_margin_inr,
    calc_target_sell_price,
    ceil_to_tick,
    effective_min_open_gap_pct,
    floor_to_tick,
)


@dataclass
class SellAction:
    lot_id: str
    decision: QuoteDecision
    contracts: int
    reason: str


@dataclass
class SellIntent:
    target_sell_price: Decimal
    decision: QuoteDecision
    contracts: int
    is_resting_placement: bool


@dataclass
class BuyIntent:
    target_buy_price: Decimal
    decision: QuoteDecision
    contracts: int
    required_margin_inr: Decimal
    is_resting_placement: bool


@dataclass
class EngineTickPlan:
    new_status: BotStatus
    sell_actions: list[SellAction] = field(default_factory=list)
    grid_sell_intent: SellIntent | None = None
    cancel_active_sell: bool = False
    grid_trailing_peak_update: Decimal | None = None
    trailing_peak_updates: dict[str, Decimal] = field(default_factory=dict)
    promote_center_to: Decimal | None = None
    promote_action_type: str | None = None
    buy_intent: BuyIntent | None = None
    cancel_active_buy: bool = False
    safeguard_verdict: SafeguardVerdict | None = None
    funds_exhausted: bool = False


def effective_dip_pct(bot: BotDocument, active_lots_count: int) -> Decimal:
    base = bot.strategy_config.buy_dip_pct
    if not bot.strategy_config.crash_step_widening:
        return base
    if active_lots_count >= 30:
        return base * Decimal("2.0")
    if active_lots_count >= 15:
        return base * Decimal("1.5")
    return base


def compute_usable_inr_budget(bot: BotDocument, wallet_available_inr: Decimal) -> Decimal:
    """Compute available INR funds respecting funding cushion and optional per-bot cap."""
    cfg = bot.strategy_config
    margin = bot.margin_state_inr
    cushion_mult = ONE - cfg.funding_cushion_pct
    usable_wallet = max(ZERO, wallet_available_inr * cushion_mult)

    if cfg.margin_budget_mode == "PER_BOT_CAP" and cfg.max_bot_margin_inr is not None:
        cap = cfg.max_bot_margin_inr + margin.extra_margin_added_inr
        if cfg.auto_compound_profits and bot.stats_inr.net_realized_pnl_inr > ZERO:
            cap += bot.stats_inr.net_realized_pnl_inr
        remaining_cap = max(ZERO, cap - margin.used_margin_inr)
        return min(usable_wallet, remaining_cap)

    return usable_wallet


def _step_batch_qty(bot: BotDocument, price_usd: Decimal, product: ProductSpec) -> int:
    cfg = bot.strategy_config
    ref_px = price_usd if price_usd > ZERO else max(product.tick_size, bot.center_point_usd)
    return max(
        1,
        calc_order_contracts(
            cfg.order_size_mode,
            cfg.order_size_value,
            ref_px,
            product.contract_value,
            bot.inr_conversion_rate,
            cfg.leverage,
        ),
    )


def _step_sell_price(
    bot: BotDocument,
    base_price_usd: Decimal,
    qty: int,
    product: ProductSpec,
    sell_pct_override: Decimal | None = None,
    tp_mode_override: str | None = None,
) -> Decimal:
    cfg = bot.strategy_config
    pct = sell_pct_override if sell_pct_override is not None else cfg.sell_profit_pct
    return calc_target_sell_price(
        entry_price_usd=base_price_usd,
        sell_profit_pct=pct,
        tick_size=product.tick_size,
        contract_value=product.contract_value,
        contracts=max(1, qty),
        entry_fee_inr=ZERO,
        entry_gst_inr=ZERO,
        accrued_funding_inr=ZERO,
        inr_rate=bot.inr_conversion_rate,
        exit_maker_rate=product.maker_commission_rate,
        gst_rate=cfg.gst_rate,
        tp_mode=tp_mode_override if tp_mode_override is not None else cfg.tp_mode,
    )


def sync_primary_order_fields(bot: BotDocument) -> None:
    """Keep legacy scalar OID/price summary fields synchronized with Rung #1 of the 5x5 window."""
    if bot.active_buy_orders:
        bot.active_buy_orders.sort(key=lambda s: s.target_price_usd, reverse=True)
        for idx, slot in enumerate(bot.active_buy_orders, start=1):
            slot.rung_index = idx
        b1 = bot.active_buy_orders[0]
        bot.active_buy_client_oid = b1.client_order_id
        bot.active_buy_exchange_oid = b1.exchange_order_id
        bot.active_buy_order_price_usd = b1.target_price_usd
        bot.next_buy_price_usd = b1.target_price_usd
    else:
        bot.active_buy_client_oid = None
        bot.active_buy_exchange_oid = None
        bot.active_buy_order_price_usd = None

    if bot.active_sell_orders:
        bot.active_sell_orders.sort(key=lambda s: s.target_price_usd)
        for idx, slot in enumerate(bot.active_sell_orders, start=1):
            slot.rung_index = idx
        s1 = bot.active_sell_orders[0]
        bot.active_sell_client_oid = s1.client_order_id
        bot.active_sell_exchange_oid = s1.exchange_order_id
        bot.active_sell_order_price_usd = s1.target_price_usd
        bot.active_sell_order_size = s1.size
        bot.next_sell_price_usd = s1.target_price_usd
    else:
        bot.active_sell_client_oid = None
        bot.active_sell_exchange_oid = None
        bot.active_sell_order_price_usd = None
        bot.active_sell_order_size = 0


def _min_rung_gap(ref_price: Decimal, step_pct: Decimal, tick_size: Decimal) -> Decimal:
    """Minimum separation required between C or adjacent rungs (0.50x smaller configured step)."""
    return max(tick_size, floor_to_tick(ref_price * step_pct * Decimal("0.50"), tick_size))


def _non_adopted_slice_min_price(
    bot: BotDocument,
    open_lots: list[PositionLot] | None,
    slot_qty: int,
    offset_contracts: int,
    product: ProductSpec,
) -> Decimal | None:
    """
    Compute the minimum net-profitable sell price for the next `slot_qty` contracts
    after skipping `offset_contracts` already allocated to lower sell rungs, matching
    the exact lot-closing priority of `apply_recorded_grid_sell_fill`. Only enforces cost
    floors on non-adopted (bot-bought) lots so pre-existing adopted bags continue grid trading.
    """
    if not open_lots or slot_qty <= 0:
        return None
    ordered = sorted(
        (l for l in open_lots if l.remaining_contracts > 0),
        key=lambda l: (l.entry_price_usd, 1 if l.is_adopted else 0, -l.sequence_no),
    )
    skip = max(0, offset_contracts)
    rem = slot_qty
    weighted_entry_sum = ZERO
    entry_fee_sum = ZERO
    entry_gst_sum = ZERO
    funding_sum = ZERO
    covered_non_adopted = 0

    for lot in ordered:
        avail = lot.remaining_contracts
        if skip >= avail:
            skip -= avail
            continue
        usable = avail - skip
        skip = 0
        take = min(rem, usable)
        rem -= take
        if not lot.is_adopted:
            weighted_entry_sum += lot.entry_price_usd * Decimal(take)
            ratio = Decimal(take) / Decimal(max(1, lot.contracts))
            entry_fee_sum += (lot.entry_fee_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            entry_gst_sum += (lot.entry_gst_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            funding_sum += (lot.accrued_funding_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            covered_non_adopted += take
        if rem <= 0:
            break

    if covered_non_adopted <= 0:
        return None
    avg_entry = weighted_entry_sum / Decimal(covered_non_adopted)
    cfg = bot.strategy_config
    min_profit_pct = max(min(cfg.buy_dip_pct, cfg.sell_profit_pct), Decimal("0.0006"))
    return calc_target_sell_price(
        entry_price_usd=avg_entry,
        sell_profit_pct=min_profit_pct,
        tick_size=product.tick_size,
        contract_value=product.contract_value,
        contracts=covered_non_adopted,
        entry_fee_inr=entry_fee_sum,
        entry_gst_inr=entry_gst_sum,
        accrued_funding_inr=funding_sum,
        inr_rate=bot.inr_conversion_rate,
        exit_maker_rate=product.maker_commission_rate,
        gst_rate=cfg.gst_rate,
        tp_mode=cfg.tp_mode,
    )


def build_desired_sell_slots(
    bot: BotDocument,
    sellable_contracts: int,
    product: ProductSpec,
    preserve_existing: bool = True,
    open_lots: list[PositionLot] | None = None,
) -> list[GridOrderSlot]:
    """
    Build up to `grid_window_size` (5) Sell limit slots strictly above Center C,
    capped by actual sellable inventory contracts on Delta, enforcing profit safety
    on bot-bought lots and automatically bridging any multi-rung gap.
    """
    if sellable_contracts <= 0 or bot.center_point_usd <= ZERO:
        return []

    cfg = bot.strategy_config
    max_slots = max(1, min(5, cfg.grid_window_size))
    min_step = min(cfg.buy_dip_pct, cfg.sell_profit_pct)
    max_sell_step = max(min_step, cfg.sell_profit_pct)

    s1_est_q = min(sellable_contracts, max(1, _step_batch_qty(bot, bot.center_point_usd, product)))
    s1_grid_min = _step_sell_price(bot, bot.center_point_usd, s1_est_q, product, tp_mode_override=cfg.tp_mode)
    s1_cost_floor = _non_adopted_slice_min_price(bot, open_lots, s1_est_q, 0, product)
    sell_anchor = bot.center_point_usd
    if s1_cost_floor is not None and s1_cost_floor > s1_grid_min:
        implied_anchor = floor_to_tick(s1_cost_floor / (ONE + max_sell_step), product.tick_size)
        if implied_anchor > sell_anchor:
            sell_anchor = implied_anchor

    slots: list[GridOrderSlot] = []
    preserved_offset = 0
    if preserve_existing and bot.active_sell_orders:
        cur = sell_anchor
        for s in sorted(bot.active_sell_orders, key=lambda x: x.target_price_usd):
            if len(slots) >= max_slots:
                break
            est_next_q = min(
                max(0, sellable_contracts - preserved_offset),
                max(1, _step_batch_qty(bot, max(cur, bot.center_point_usd), product)),
            )
            slot_cost_floor = _non_adopted_slice_min_price(bot, open_lots, est_next_q, preserved_offset, product)
            min_allowed = cur + _min_rung_gap(cur, min_step, product.tick_size)
            if slot_cost_floor is not None:
                min_allowed = max(min_allowed, slot_cost_floor)
            if s.target_price_usd <= cur or s.target_price_usd < min_allowed:
                continue

            # Bridge any multi-rung void (> ~1.95x step) before keeping a distant sell order
            for _ in range(max_slots):
                if len(slots) >= max_slots or preserved_offset >= sellable_contracts:
                    break
                cur_floor_anchor = cur
                gap_q = min(
                    max(0, sellable_contracts - preserved_offset),
                    max(1, _step_batch_qty(bot, cur, product)),
                )
                gap_cost_floor = _non_adopted_slice_min_price(bot, open_lots, gap_q, preserved_offset, product)
                if gap_cost_floor is not None and gap_cost_floor > _step_sell_price(bot, cur, gap_q, product):
                    implied_c = floor_to_tick(gap_cost_floor / (ONE + max_sell_step), product.tick_size)
                    if implied_c > cur_floor_anchor:
                        cur_floor_anchor = implied_c
                max_gap = max(
                    product.tick_size * Decimal("2"),
                    ceil_to_tick(cur_floor_anchor * max_sell_step * Decimal("1.95"), product.tick_size),
                )
                if (s.target_price_usd - cur_floor_anchor) <= max_gap:
                    break
                step_mode = cfg.tp_mode if len(slots) == 0 else "STRICT_GROSS_PCT"
                fill_px = _step_sell_price(bot, cur, gap_q, product, tp_mode_override=step_mode)
                if gap_cost_floor is not None:
                    fill_px = max(fill_px, gap_cost_floor)
                if fill_px <= cur:
                    fill_px = cur + product.tick_size
                fill_sep = _min_rung_gap(fill_px, min_step, product.tick_size)
                if fill_px > s.target_price_usd - fill_sep:
                    break
                new_q = min(
                    max(1, sellable_contracts - preserved_offset),
                    max(1, _step_batch_qty(bot, fill_px, product)),
                )
                slots.append(
                    GridOrderSlot(
                        rung_index=len(slots) + 1,
                        side=OrderSide.SELL,
                        target_price_usd=fill_px,
                        size=new_q,
                        state="pending",
                    )
                )
                cur = fill_px
                preserved_offset += new_q

            if len(slots) < max_slots and preserved_offset < sellable_contracts:
                min_sell_sep = _min_rung_gap(cur, min_step, product.tick_size)
                keep_q = min(
                    max(1, sellable_contracts - preserved_offset),
                    max(1, _step_batch_qty(bot, s.target_price_usd, product)),
                )
                keep_floor = _non_adopted_slice_min_price(bot, open_lots, keep_q, preserved_offset, product)
                min_req = cur + min_sell_sep
                if keep_floor is not None:
                    min_req = max(min_req, keep_floor)
                if s.target_price_usd >= min_req:
                    slots.append(s.model_copy())
                    cur = s.target_price_usd
                    preserved_offset += keep_q

    # Allocate inventory across existing/new rungs up to max_slots & enforce per-slice profit floor
    remaining = sellable_contracts
    allocated_offset = 0
    sized_slots: list[GridOrderSlot] = []
    for s in slots:
        if remaining <= 0:
            break
        q = min(remaining, max(1, _step_batch_qty(bot, s.target_price_usd, product)))
        slice_floor = _non_adopted_slice_min_price(bot, open_lots, q, allocated_offset, product)
        prev_px = sized_slots[-1].target_price_usd if sized_slots else bot.center_point_usd
        min_sep_prev = _min_rung_gap(prev_px, min_step, product.tick_size)
        if slice_floor is not None and s.target_price_usd < slice_floor:
            bumped = max(slice_floor, prev_px + min_sep_prev)
            s = GridOrderSlot(
                rung_index=len(sized_slots) + 1,
                side=OrderSide.SELL,
                target_price_usd=bumped,
                size=q,
                state="pending",
            )
        elif sized_slots and s.target_price_usd < prev_px + min_sep_prev:
            continue
        s.size = q
        sized_slots.append(s)
        remaining -= q
        allocated_offset += q

    cur = sized_slots[-1].target_price_usd if sized_slots else sell_anchor
    while len(sized_slots) < max_slots and remaining > 0:
        est_q = min(remaining, max(1, _step_batch_qty(bot, cur, product)))
        # S1 uses configured tp_mode; S2..S5 above S1 advance by clean sell_profit_pct steps without 5x fee stacking
        step_mode = cfg.tp_mode if len(sized_slots) == 0 else "STRICT_GROSS_PCT"
        next_px = _step_sell_price(bot, cur, est_q, product, tp_mode_override=step_mode)
        slice_floor = _non_adopted_slice_min_price(bot, open_lots, est_q, allocated_offset, product)
        if slice_floor is not None:
            next_px = max(next_px, slice_floor)
        if next_px <= cur:
            next_px = cur + product.tick_size
        q = min(remaining, max(1, _step_batch_qty(bot, next_px, product)))
        sized_slots.append(
            GridOrderSlot(
                rung_index=len(sized_slots) + 1,
                side=OrderSide.SELL,
                target_price_usd=next_px,
                size=q,
                state="pending",
            )
        )
        cur = next_px
        remaining -= q
        allocated_offset += q

    for idx, s in enumerate(sized_slots, start=1):
        s.rung_index = idx
    return sized_slots


def build_desired_buy_slots(
    bot: BotDocument,
    open_lots: list[PositionLot],
    usable_new_inr: Decimal | None,
    product: ProductSpec,
    preserve_existing: bool = True,
) -> list[GridOrderSlot]:
    """
    Build up to `grid_window_size` (5) Buy limit slots below Center C,
    preserving aligned open exchange buys while bridging any multi-rung gap below C
    and adding new rungs only while free INR budget permits (when supplied).
    """
    if bot.center_point_usd <= ZERO:
        return []

    cfg = bot.strategy_config
    max_slots = max(1, min(5, cfg.grid_window_size))
    dip = effective_dip_pct(bot, len([l for l in open_lots if l.remaining_contracts > 0]))
    min_step = min(dip, cfg.sell_profit_pct)
    if cfg.max_open_lots is not None:
        headroom = max(0, cfg.max_open_lots - len([l for l in open_lots if l.remaining_contracts > 0]))
        max_slots = min(max_slots, headroom)
    if max_slots <= 0:
        return []

    slots: list[GridOrderSlot] = []
    if preserve_existing and bot.active_buy_orders:
        cur = bot.center_point_usd
        for b in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True):
            if len(slots) >= max_slots:
                break
            if b.target_price_usd >= cur:
                continue
            if bot.max_buy_price_usd is not None and b.target_price_usd > bot.max_buy_price_usd:
                continue
            min_buy_sep = _min_rung_gap(cur, min_step, product.tick_size)
            if b.target_price_usd > cur - min_buy_sep:
                continue

            # Bridge any multi-rung void (> ~1.95x dip step) before keeping a distant buy order
            for _ in range(max_slots):
                if len(slots) >= max_slots:
                    break
                max_gap = max(
                    product.tick_size * Decimal("2"),
                    ceil_to_tick(cur * dip * Decimal("1.95"), product.tick_size),
                )
                if (cur - b.target_price_usd) <= max_gap:
                    break
                fill_px = floor_to_tick(cur * (ONE - dip), product.tick_size)
                if fill_px <= product.tick_size or fill_px >= cur:
                    break
                if bot.max_buy_price_usd is not None and fill_px > bot.max_buy_price_usd:
                    cur = fill_px
                    continue
                fill_sep = _min_rung_gap(fill_px, min_step, product.tick_size)
                if fill_px < b.target_price_usd + fill_sep:
                    break
                slots.append(
                    GridOrderSlot(
                        rung_index=len(slots) + 1,
                        side=OrderSide.BUY,
                        target_price_usd=fill_px,
                        size=_step_batch_qty(bot, fill_px, product),
                        state="pending",
                    )
                )
                cur = fill_px

            if len(slots) < max_slots:
                min_buy_sep = _min_rung_gap(cur, min_step, product.tick_size)
                if b.target_price_usd <= cur - min_buy_sep and (
                    bot.max_buy_price_usd is None or b.target_price_usd <= bot.max_buy_price_usd
                ):
                    slots.append(b.model_copy())
                    cur = b.target_price_usd

    cur = slots[-1].target_price_usd if slots else bot.center_point_usd
    for _ in range(100):
        if len(slots) >= max_slots:
            break
        next_px = floor_to_tick(cur * (ONE - dip), product.tick_size)
        if next_px <= product.tick_size or next_px >= cur:
            break
        if bot.max_buy_price_usd is not None and next_px > bot.max_buy_price_usd:
            cur = next_px
            continue
        q = _step_batch_qty(bot, next_px, product)
        slots.append(
            GridOrderSlot(
                rung_index=len(slots) + 1,
                side=OrderSide.BUY,
                target_price_usd=next_px,
                size=q,
                state="pending",
            )
        )
        cur = next_px

    if usable_new_inr is None:
        for idx, s in enumerate(slots, start=1):
            s.rung_index = idx
        return slots

    # Filter rungs sequentially against real funds:
    # Existing live exchange buys already have their margin locked by Delta;
    # newly created rungs require usable_new_inr >= req_margin.
    funded: list[GridOrderSlot] = []
    budget_left = usable_new_inr
    for s in slots:
        has_live_exch = bool(s.exchange_order_id and s.state == "open")
        if has_live_exch:
            funded.append(s)
            continue
        q = _step_batch_qty(bot, s.target_price_usd, product)
        s.size = q
        req_margin = calc_slot_margin_inr(
            s.target_price_usd,
            q,
            product.contract_value,
            cfg.leverage,
            bot.inr_conversion_rate,
            product.taker_commission_rate,
            cfg.gst_rate,
        )
        if cfg.buy_until_funds_exhausted and budget_left < req_margin:
            break
        budget_left -= req_margin
        funded.append(s)

    for idx, s in enumerate(funded, start=1):
        s.rung_index = idx
    return funded


def shift_window_on_buy_fill(
    bot: BotDocument,
    prev_center: Decimal,
    fill_price_usd: Decimal,
    open_lots: list[PositionLot],
    order_id: str | None,
    client_order_id: str | None,
    product: ProductSpec,
) -> None:
    """
    On Buy execution at `-1x`:
    1) Remove executed buy from `active_buy_orders` (remaining B2..B5 slide up).
    2) Add a new Sell order right at `prev_center` (clamped >= fee breakeven floor) at index 1.
    3) Remove topmost Sell if total sells exceed `grid_window_size` (5), capped by available holdings.
    """
    cfg = bot.strategy_config
    max_slots = max(1, min(5, cfg.grid_window_size))

    # Remove matching filled buy slot (or top slot >= fill_price)
    removed = False
    remaining_buys: list[GridOrderSlot] = []
    for s in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True):
        if not removed and (
            (order_id and s.exchange_order_id == order_id)
            or (client_order_id and s.client_order_id == client_order_id)
            or s.target_price_usd >= fill_price_usd
        ):
            removed = True
            continue
        if s.target_price_usd < fill_price_usd:
            remaining_buys.append(s)
    bot.active_buy_orders = remaining_buys[:max_slots]

    total_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
    if total_held <= 0:
        bot.active_sell_orders = []
        sync_primary_order_fields(bot)
        return

    qty_at_prev = _step_batch_qty(bot, prev_center, product)
    if cfg.tp_mode == "STRICT_GROSS_PCT":
        min_breakeven = ceil_to_tick(fill_price_usd + product.tick_size, product.tick_size)
    else:
        min_breakeven = _step_sell_price(bot, fill_price_usd, qty_at_prev, product, sell_pct_override=Decimal("0.0006"))

    if prev_center > fill_price_usd:
        new_s1_px = max(ceil_to_tick(prev_center, product.tick_size), min_breakeven)
    else:
        new_s1_px = _step_sell_price(bot, fill_price_usd, qty_at_prev, product)

    min_step = min(cfg.buy_dip_pct, cfg.sell_profit_pct)
    min_sell_sep = _min_rung_gap(new_s1_px, min_step, product.tick_size)
    kept_sells = [
        s
        for s in sorted(bot.active_sell_orders, key=lambda x: x.target_price_usd)
        if s.target_price_usd >= new_s1_px + min_sell_sep
    ]
    new_slot = GridOrderSlot(
        rung_index=1,
        side=OrderSide.SELL,
        target_price_usd=new_s1_px,
        size=min(total_held, _step_batch_qty(bot, new_s1_px, product)),
        state="pending",
    )
    merged = [new_slot] + kept_sells
    bot.active_sell_orders = build_desired_sell_slots(
        _clone_with_sells(bot, merged),
        total_held,
        product,
        preserve_existing=True,
        open_lots=open_lots,
    )
    sync_primary_order_fields(bot)


def _clone_with_buys(bot: BotDocument, buys: list[GridOrderSlot]) -> BotDocument:
    cloned = bot.model_copy()
    cloned.active_buy_orders = buys
    return cloned


def shift_window_on_sell_fill(
    bot: BotDocument,
    prev_center: Decimal,
    exit_price_usd: Decimal,
    open_lots: list[PositionLot],
    order_id: str | None,
    client_order_id: str | None,
    product: ProductSpec,
) -> None:
    """
    On Sell execution at `+1x`:
    1) Remove filled sell from `active_sell_orders` (remaining S2..S5 slide down; S5 refills if held inventory >= 5).
    2) Add new Buy order at `prev_center` (clamped <= max_buy_price_usd) and drop bottommost B5 if > 5.
    """
    cfg = bot.strategy_config
    max_slots = max(1, min(5, cfg.grid_window_size))

    removed = False
    remaining_sells: list[GridOrderSlot] = []
    for s in sorted(bot.active_sell_orders, key=lambda x: x.target_price_usd):
        if not removed and (
            (order_id and s.exchange_order_id == order_id)
            or (client_order_id and s.client_order_id == client_order_id)
            or s.target_price_usd <= exit_price_usd
        ):
            removed = True
            continue
        if s.target_price_usd > exit_price_usd:
            remaining_sells.append(s)

    total_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
    bot.active_sell_orders = build_desired_sell_slots(
        _clone_with_sells(bot, remaining_sells[:max_slots]),
        total_held,
        product,
        preserve_existing=True,
        open_lots=open_lots,
    )

    dip = effective_dip_pct(bot, len([l for l in open_lots if l.remaining_contracts > 0]))
    min_step = min(dip, cfg.sell_profit_pct)
    if prev_center < exit_price_usd:
        b1_px = floor_to_tick(prev_center, product.tick_size)
    else:
        b1_px = floor_to_tick(exit_price_usd * (ONE - dip), product.tick_size)

    if b1_px > product.tick_size and (bot.max_buy_price_usd is None or b1_px <= bot.max_buy_price_usd):
        kept_buys: list[GridOrderSlot] = []
        for b in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True):
            ref = kept_buys[-1].target_price_usd if kept_buys else b1_px
            step_gap = _min_rung_gap(ref, min_step, product.tick_size)
            if b.target_price_usd <= ref - step_gap:
                kept_buys.append(b)
        new_buy = GridOrderSlot(
            rung_index=1,
            side=OrderSide.BUY,
            target_price_usd=b1_px,
            size=_step_batch_qty(bot, b1_px, product),
            state="pending",
        )
        bot.active_buy_orders = build_desired_buy_slots(
            _clone_with_buys(bot, [new_buy] + kept_buys),
            open_lots,
            None,
            product,
            preserve_existing=True,
        )
    else:
        filtered_buys = [
            b
            for b in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True)
            if b.target_price_usd < exit_price_usd
            and (bot.max_buy_price_usd is None or b.target_price_usd <= bot.max_buy_price_usd)
        ]
        bot.active_buy_orders = build_desired_buy_slots(
            _clone_with_buys(bot, filtered_buys),
            open_lots,
            None,
            product,
            preserve_existing=True,
        )

    sync_primary_order_fields(bot)


def shift_window_on_flat_rally_step(
    bot: BotDocument,
    prev_center: Decimal,
    new_center: Decimal,
    open_lots: list[PositionLot],
    product: ProductSpec,
) -> None:
    """
    When Flat (`net_contracts == 0`) and market rallies `+Jump%` above C:
    Promote C up `+1x`, place 1 Buy order at `prev_center` (<= max_buy_price_usd),
    keep existing middle Buy rungs untouched, and trim ONLY bottommost Buy if > S.
    """
    cfg = bot.strategy_config
    max_slots = max(1, min(5, cfg.grid_window_size))
    dip = effective_dip_pct(bot, len([l for l in open_lots if l.remaining_contracts > 0]))
    min_step = min(dip, cfg.sell_profit_pct)
    b1_px = floor_to_tick(prev_center, product.tick_size)

    if b1_px > product.tick_size and (bot.max_buy_price_usd is None or b1_px <= bot.max_buy_price_usd):
        kept_buys: list[GridOrderSlot] = []
        for b in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True):
            ref = kept_buys[-1].target_price_usd if kept_buys else b1_px
            step_gap = _min_rung_gap(ref, min_step, product.tick_size)
            if b.target_price_usd <= ref - step_gap:
                kept_buys.append(b)
        new_buy = GridOrderSlot(
            rung_index=1,
            side=OrderSide.BUY,
            target_price_usd=b1_px,
            size=_step_batch_qty(bot, b1_px, product),
            state="pending",
        )
        bot.active_buy_orders = ([new_buy] + kept_buys)[:max_slots]
    else:
        bot.active_buy_orders = [
            b
            for b in sorted(bot.active_buy_orders, key=lambda x: x.target_price_usd, reverse=True)
            if b.target_price_usd < new_center
            and (bot.max_buy_price_usd is None or b.target_price_usd <= bot.max_buy_price_usd)
        ][:max_slots]

    sync_primary_order_fields(bot)


def _clone_with_sells(bot: BotDocument, sells: list[GridOrderSlot]) -> BotDocument:
    cloned = bot.model_copy()
    cloned.active_sell_orders = sells
    return cloned


def compute_next_sell_price(
    bot: BotDocument,
    open_lots: list[PositionLot],
    product: ProductSpec,
    override_center: Decimal | None = None,
) -> Decimal | None:
    """Compute Next Sell trigger price when net holdings > 0."""
    active = [l for l in open_lots if l.remaining_contracts > 0]
    total_qty = sum(l.remaining_contracts for l in active)
    if total_qty <= 0:
        return None

    cfg = bot.strategy_config
    if cfg.strategy_mode == "RECORDED_POINT_GRID":
        if override_center is None and bot.active_sell_orders:
            lowest_slot = min(bot.active_sell_orders, key=lambda s: s.target_price_usd)
            if lowest_slot.target_price_usd > ZERO:
                return lowest_slot.target_price_usd
        center = override_center if override_center is not None else bot.center_point_usd
        if center <= ZERO:
            return None
        sell_qty = min(total_qty, _step_batch_qty(bot, center, product))
        grid_px = _step_sell_price(bot, center, sell_qty, product)
        cost_floor = _non_adopted_slice_min_price(bot, active, sell_qty, 0, product)
        return max(grid_px, cost_floor) if cost_floor is not None else grid_px

    return min(l.target_sell_price_usd for l in active)


def compute_next_buy_price(
    bot: BotDocument,
    open_lots: list[PositionLot],
    tick_size: Decimal,
    override_center: Decimal | None = None,
) -> Decimal | None:
    """Compute Next Buy price below Recorded Center Point C, respecting Upper Buy Limit."""
    if override_center is None and bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID" and bot.active_buy_orders:
        top_buy = max(b.target_price_usd for b in bot.active_buy_orders)
        if top_buy > tick_size and (bot.max_buy_price_usd is None or top_buy <= bot.max_buy_price_usd):
            return top_buy

    center = override_center if override_center is not None else bot.center_point_usd
    active_lots = [l for l in open_lots if l.remaining_contracts > 0]
    dip = effective_dip_pct(bot, len(active_lots))
    candidate = floor_to_tick(center * (ONE - dip), tick_size)

    if bot.strategy_config.strategy_mode != "RECORDED_POINT_GRID":
        # PROFIT_FLOOR_LOTS anti-clustering
        gap_pct = effective_min_open_gap_pct(dip, bot.strategy_config.min_open_gap_pct)
        if gap_pct > ZERO and active_lots:
            for _ in range(15):
                too_close = any(
                    abs(candidate - lot.entry_price_usd) / lot.entry_price_usd < gap_pct
                    for lot in active_lots
                )
                if not too_close:
                    break
                candidate = floor_to_tick(candidate * (ONE - dip), tick_size)

        if not bot.strategy_config.allow_buy_above_lowest_open and active_lots:
            lowest_open = min(lot.entry_price_usd for lot in active_lots)
            ceiling_under_open = floor_to_tick(lowest_open * (ONE - gap_pct), tick_size)
            if candidate > ceiling_under_open:
                candidate = ceiling_under_open

    if candidate <= tick_size:
        return None
    if bot.max_buy_price_usd is not None and candidate > bot.max_buy_price_usd:
        return None
    return candidate


def adopt_exchange_surplus_lots(
    bot: BotDocument,
    open_lots: list[PositionLot],
    surplus_contracts: int,
    exchange_entry_price_usd: Decimal,
    quote: MarketQuote,
    product: ProductSpec,
    now: datetime,
) -> tuple[list[PositionLot], ExecutionPoint | None]:
    """
    Adopt pre-existing or manually added exchange Long contracts into Virtual Lots.
    Splits surplus into configured batch sizes with laddered sell_profit_pct targets
    strictly >= net profit floor above exchange entry_price so lots sell step-by-step on every up.
    """
    if surplus_contracts <= 0:
        return [], None

    cfg = bot.strategy_config
    entry_anchor = exchange_entry_price_usd if exchange_entry_price_usd > ZERO else quote.ltp
    if entry_anchor <= ZERO:
        return [], None

    prev_center = bot.center_point_usd
    step_qty = calc_order_contracts(
        cfg.order_size_mode,
        cfg.order_size_value,
        entry_anchor,
        product.contract_value,
        bot.inr_conversion_rate,
        cfg.leverage,
    )
    step_qty = max(1, step_qty)

    # Minimum profit-safe exit above exchange cost basis
    est_entry_notional_inr = entry_anchor * Decimal(step_qty) * product.contract_value * bot.inr_conversion_rate
    est_fee = (est_entry_notional_inr * product.maker_commission_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    est_gst = (est_fee * cfg.gst_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    min_profit_tp = calc_target_sell_price(
        entry_price_usd=entry_anchor,
        sell_profit_pct=cfg.sell_profit_pct,
        tick_size=product.tick_size,
        contract_value=product.contract_value,
        contracts=step_qty,
        entry_fee_inr=est_fee,
        entry_gst_inr=est_gst,
        accrued_funding_inr=ZERO,
        inr_rate=bot.inr_conversion_rate,
        exit_maker_rate=product.maker_commission_rate,
        gst_rate=cfg.gst_rate,
        tp_mode=cfg.tp_mode,
    )

    # Anchor initial target according to active strategy mode
    if cfg.strategy_mode == "RECORDED_POINT_GRID":
        cur_tp = (
            _step_sell_price(bot, bot.center_point_usd, step_qty, product)
            if bot.center_point_usd > ZERO
            else min_profit_tp
        )
    elif quote.ltp > ZERO and quote.best_bid >= min_profit_tp:
        upside_start = max(
            quote.ltp + product.tick_size,
            ceil_to_tick(quote.ltp * (ONE + cfg.sell_profit_pct), product.tick_size),
        )
        cur_tp = max(min_profit_tp, upside_start)
    else:
        cur_tp = min_profit_tp

    adopted: list[PositionLot] = []
    remaining = surplus_contracts
    tranche_idx = 0

    while remaining > 0:
        lot_qty = min(step_qty, remaining)
        remaining -= lot_qty
        bot.sequence_counter += 1
        seq = bot.sequence_counter

        if tranche_idx > 0:
            if cfg.strategy_mode == "RECORDED_POINT_GRID":
                cur_tp = max(
                    cur_tp + product.tick_size,
                    _step_sell_price(bot, cur_tp, lot_qty, product),
                )
            else:
                cur_tp = max(
                    cur_tp + product.tick_size,
                    ceil_to_tick(cur_tp * (ONE + cfg.sell_profit_pct), product.tick_size),
                )

        notional_inr = entry_anchor * Decimal(lot_qty) * product.contract_value * bot.inr_conversion_rate
        lot_fee = (notional_inr * product.maker_commission_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lot_gst = (lot_fee * cfg.gst_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        lot = PositionLot(
            lot_id=f"lot_{bot.bot_id}_{seq:04d}",
            bot_id=bot.bot_id,
            user_id=bot.user_id,
            sequence_no=seq,
            environment=bot.environment,
            symbol=bot.symbol,
            product_id=bot.product_id,
            contract_value=product.contract_value,
            center_before_entry_usd=prev_center,
            is_adopted=True,
            entry_client_oid=f"adopted_{bot.bot_id}_{seq}",
            bid_at_entry=quote.best_bid,
            ask_at_entry=quote.best_ask,
            entry_price_usd=entry_anchor,
            contracts=lot_qty,
            remaining_contracts=lot_qty,
            target_sell_price_usd=cur_tp,
            entry_fee_inr=lot_fee,
            entry_gst_inr=lot_gst,
            chart_line={
                "visible": True,
                "entry_line_color": "#2563EB",
                "tp_line_color": "#D97706",
                "label": f"ADOPTED #{seq} (+{lot_qty}) @ ${entry_anchor}",
            },
            status=LotStatus.OPEN_ACTIVE,
            opened_at=now,
            updated_at=now,
        )
        open_lots.append(lot)
        adopted.append(lot)
        tranche_idx += 1

    recompute_exchange_position_summary(bot, open_lots, product)
    if cfg.strategy_mode == "RECORDED_POINT_GRID":
        total_held_all = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
        bot.active_sell_orders = build_desired_sell_slots(
            bot, total_held_all, product, preserve_existing=True, open_lots=open_lots
        )
        sync_primary_order_fields(bot)
    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
    bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
    if bot.status not in {BotStatus.PAUSED, BotStatus.STOPPED, BotStatus.UPPER_LIMIT_SELL_ONLY}:
        bot.status = BotStatus.HOLDING_ACTIVE
    bot.updated_at = now

    exec_point = ExecutionPoint(
        event_id=f"exec_{uuid4().hex[:10]}",
        bot_id=bot.bot_id,
        user_id=bot.user_id,
        lot_id=adopted[0].lot_id,
        action="ADOPTED_HOLDINGS",
        contracts_delta=surplus_contracts,
        net_contracts_after=bot.exchange_net_position.net_contracts,
        execution_price_usd=entry_anchor,
        prev_center_usd=prev_center,
        new_center_usd=bot.center_point_usd,
        next_buy_after_usd=bot.next_buy_price_usd,
        next_sell_after_usd=bot.next_sell_price_usd,
        executed_at=now,
    )
    return adopted, exec_point


def recompute_exchange_position_summary(bot: BotDocument, open_lots: list[PositionLot], product: ProductSpec) -> None:
    """Recompute open counts, blended average entry, and estimated liquidation price."""
    active = [l for l in open_lots if l.remaining_contracts > 0]
    total_qty = sum(l.remaining_contracts for l in active)
    bot.stats_inr.open_lots_count = len(active)
    bot.stats_inr.open_contracts_total = total_qty

    if total_qty <= 0:
        bot.exchange_net_position.net_contracts = 0
        bot.exchange_net_position.blended_avg_entry_usd = ZERO
        bot.exchange_net_position.liquidation_price_usd = ZERO
        bot.exchange_net_position.margin_used_inr = ZERO
        bot.margin_state_inr.used_margin_inr = ZERO
        bot.next_sell_price_usd = None
        return

    weighted_sum = sum(l.entry_price_usd * Decimal(l.remaining_contracts) for l in active)
    blended = (weighted_sum / Decimal(total_qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    used_margin_usd = (weighted_sum * product.contract_value) / Decimal(max(1, bot.strategy_config.leverage))
    used_margin_inr = (used_margin_usd * bot.inr_conversion_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    bot.exchange_net_position.net_contracts = total_qty
    bot.exchange_net_position.blended_avg_entry_usd = blended
    bot.exchange_net_position.margin_used_inr = used_margin_inr
    bot.margin_state_inr.used_margin_inr = used_margin_inr
    bot.exchange_net_position.liquidation_price_usd = calc_estimated_liquidation_price(
        blended_avg_entry_usd=blended,
        leverage=bot.strategy_config.leverage,
        extra_wallet_buffer_inr=bot.margin_state_inr.wallet_available_inr,
        total_contracts=total_qty,
        contract_value=product.contract_value,
        inr_rate=bot.inr_conversion_rate,
        mmr=product.maintenance_margin,
    )
    bot.next_sell_price_usd = compute_next_sell_price(bot, active, product)


def apply_startup_catchup(
    bot: BotDocument,
    open_lots: list[PositionLot],
    quote: MarketQuote,
    book: L2OrderBook | None,
    product: ProductSpec,
    now: datetime,
) -> tuple[list[SellAction], ExecutionPoint | None]:
    """
    Startup / Reconnect Catch-Up:
    1) Identify overdue profitable sells (`PROFIT_FLOOR_LOTS` lots or `RECORDED_POINT_GRID` jump).
    2) If flat (`NetContracts == 0`) or higher than all overdue exits and `live_LTP > center_point_usd`,
       promote Recorded Price C = min(live_LTP, max_buy_price_usd).
    """
    active = sorted(
        (l for l in open_lots if l.remaining_contracts > 0),
        key=lambda x: x.entry_price_usd if bot.strategy_config.strategy_mode == "RECORDED_POINT_GRID" else x.target_sell_price_usd,
    )
    sell_actions: list[SellAction] = []
    highest_overdue_target = bot.center_point_usd
    cfg = bot.strategy_config

    if cfg.strategy_mode == "RECORDED_POINT_GRID" and active:
        grid_tp = compute_next_sell_price(bot, active, product)
        if grid_tp is not None and quote.best_bid >= grid_tp:
            total_held = sum(l.remaining_contracts for l in active)
            sell_qty = min(
                total_held,
                max(
                    1,
                    calc_order_contracts(
                        cfg.order_size_mode,
                        cfg.order_size_value,
                        bot.center_point_usd,
                        product.contract_value,
                        bot.inr_conversion_rate,
                        cfg.leverage,
                    ),
                ),
            )
            decision = select_sell_quote(grid_tp, quote, book, product.tick_size)
            sell_actions.append(SellAction(active[0].lot_id, decision, sell_qty, "STARTUP_GRID_JUMP_SELL"))
            highest_overdue_target = max(highest_overdue_target, decision.limit_price)
    else:
        for lot in active:
            if quote.best_bid >= lot.target_sell_price_usd:
                decision = select_sell_quote(lot.target_sell_price_usd, quote, book, product.tick_size)
                sell_actions.append(SellAction(lot.lot_id, decision, lot.remaining_contracts, "STARTUP_OVERDUE_PROFIT_SELL"))
                highest_overdue_target = max(highest_overdue_target, decision.limit_price)

    remaining_lots = [l for l in active if all(s.lot_id != l.lot_id for s in sell_actions)]
    catchup_event: ExecutionPoint | None = None

    should_catchup_center = cfg.startup_catchup_center and (
        cfg.strategy_mode != "RECORDED_POINT_GRID" or not remaining_lots
    )
    if should_catchup_center:
        candidate_center = quote.ltp
        if bot.max_buy_price_usd is not None:
            candidate_center = min(candidate_center, bot.max_buy_price_usd)

        effective_ref = max(bot.center_point_usd, highest_overdue_target)
        if candidate_center > effective_ref:
            prev_c = bot.center_point_usd
            bot.center_point_usd = candidate_center
            bot.next_buy_price_usd = compute_next_buy_price(bot, remaining_lots, product.tick_size)
            bot.next_sell_price_usd = compute_next_sell_price(bot, remaining_lots, product)
            bot.updated_at = now
            catchup_event = ExecutionPoint(
                event_id=f"exec_{uuid4().hex[:10]}",
                bot_id=bot.bot_id,
                user_id=bot.user_id,
                action="STARTUP_CATCHUP",
                contracts_delta=0,
                net_contracts_after=sum(l.remaining_contracts for l in remaining_lots),
                execution_price_usd=quote.ltp,
                prev_center_usd=prev_c,
                new_center_usd=bot.center_point_usd,
                next_buy_after_usd=bot.next_buy_price_usd,
                next_sell_after_usd=bot.next_sell_price_usd,
                executed_at=now,
            )

    return sell_actions, catchup_event


def evaluate_tick_actions(
    bot: BotDocument,
    open_lots: list[PositionLot],
    quote: MarketQuote,
    book: L2OrderBook | None,
    product: ProductSpec,
    wallet_available_inr: Decimal,
    now: datetime,
) -> EngineTickPlan:
    """Evaluate all sell targets, trailing TP, rally trailing, safeguards, and buy orders on a market tick."""
    if bot.status in {BotStatus.PAUSED, BotStatus.STOPPED}:
        return EngineTickPlan(new_status=bot.status)

    cfg = bot.strategy_config
    active_lots = [l for l in open_lots if l.remaining_contracts > 0]
    has_holdings = len(active_lots) > 0

    # Auto-clear any legacy cooldown status since cooldown period is removed
    if bot.status == BotStatus.COOLDOWN_VELOCITY:
        bot.cooldown_until = None

    # Handle WAITING_TRIGGER startup price before trading
    if bot.status == BotStatus.WAITING_TRIGGER and bot.trigger_start_price_usd is not None:
        hit_trigger = (
            (bot.initial_start_ltp_usd >= bot.trigger_start_price_usd and quote.ltp <= bot.trigger_start_price_usd)
            or (bot.initial_start_ltp_usd < bot.trigger_start_price_usd and quote.ltp >= bot.trigger_start_price_usd)
        )
        if not hit_trigger:
            return EngineTickPlan(new_status=BotStatus.WAITING_TRIGGER)
        bot.center_point_usd = (
            min(quote.ltp, bot.max_buy_price_usd)
            if bot.max_buy_price_usd and bot.max_buy_price_usd > ZERO
            else quote.ltp
        )
        bot.next_buy_price_usd = compute_next_buy_price(bot, active_lots, product.tick_size)

    plan = EngineTickPlan(
        new_status=BotStatus.HOLDING_ACTIVE if has_holdings else BotStatus.ARMED_FLAT
    )
    total_held = sum(l.remaining_contracts for l in active_lots)

    # 1. Evaluate Sell Actions (Unified Recorded-Point Grid OR Per-Lot Profit Floor)
    if cfg.strategy_mode == "RECORDED_POINT_GRID":
        if total_held > 0:
            grid_sell_target = compute_next_sell_price(bot, active_lots, product)
            sell_qty = min(
                total_held,
                max(
                    1,
                    calc_order_contracts(
                        cfg.order_size_mode,
                        cfg.order_size_value,
                        bot.center_point_usd,
                        product.contract_value,
                        bot.inr_conversion_rate,
                        cfg.leverage,
                    ),
                ),
            )
            if grid_sell_target is not None:
                ref_bid_or_mark = max(quote.mark_price, quote.best_bid)
                in_band = ref_bid_or_mark <= ZERO or ref_bid_or_mark >= grid_sell_target * Decimal("0.94")
                if cfg.exit_mode == "TRAILING_TP_FLOOR":
                    if quote.best_bid >= grid_sell_target:
                        peak = max(bot.active_sell_trailing_peak_usd or ZERO, quote.best_bid)
                        if bot.active_sell_trailing_peak_usd is None or peak > bot.active_sell_trailing_peak_usd:
                            plan.grid_trailing_peak_update = peak
                        callback_trigger = peak * (ONE - cfg.trailing_tp_callback_pct)
                        s2_target = (
                            bot.active_sell_orders[1].target_price_usd
                            if len(bot.active_sell_orders) >= 2
                            else _step_sell_price(bot, grid_sell_target, sell_qty, product)
                        )
                        hit_double_tier = total_held > sell_qty and quote.best_bid >= s2_target
                        if quote.best_bid <= callback_trigger or hit_double_tier:
                            decision = select_sell_quote(grid_sell_target, quote, book, product.tick_size)
                            plan.grid_sell_intent = SellIntent(
                                target_sell_price=grid_sell_target,
                                decision=decision,
                                contracts=sell_qty,
                                is_resting_placement=False,
                            )
                elif quote.best_bid >= grid_sell_target or in_band:
                    decision = QuoteDecision(
                        ceil_to_tick(grid_sell_target, product.tick_size),
                        "limit_order",
                        quote.best_bid < grid_sell_target and quote.ltp < grid_sell_target,
                        "FIXED_JUMP_LIMIT",
                    )
                    plan.grid_sell_intent = SellIntent(
                        target_sell_price=grid_sell_target,
                        decision=decision,
                        contracts=sell_qty,
                        is_resting_placement=quote.best_bid < decision.limit_price,
                    )
        else:
            plan.cancel_active_sell = (
                bot.active_sell_exchange_oid is not None
                or bot.active_sell_client_oid is not None
                or len(bot.active_sell_orders) > 0
            )
    else:
        for lot in sorted(active_lots, key=lambda l: l.target_sell_price_usd):
            if cfg.exit_mode == "TRAILING_TP_FLOOR":
                if quote.best_bid >= lot.target_sell_price_usd:
                    peak = max(lot.trailing_peak_usd or ZERO, quote.best_bid)
                    if lot.trailing_peak_usd is None or peak > lot.trailing_peak_usd:
                        plan.trailing_peak_updates[lot.lot_id] = peak
                    callback_trigger = peak * (ONE - cfg.trailing_tp_callback_pct)
                    if quote.best_bid <= callback_trigger and lot.status != LotStatus.EXIT_PLACED:
                        decision = select_sell_quote(lot.target_sell_price_usd, quote, book, product.tick_size)
                        plan.sell_actions.append(
                            SellAction(lot.lot_id, decision, lot.remaining_contracts, "TRAILING_TP_CALLBACK_TRIGGERED")
                        )
            else:
                # FIXED_LIMIT_BOOK: place OPEN_ACTIVE immediately; retry WAIT_BAND_ARMED once market approaches band
                should_place_fixed = (
                    lot.status == LotStatus.OPEN_ACTIVE and lot.exit_order_id is None
                ) or (
                    lot.status == LotStatus.WAIT_BAND_ARMED
                    and lot.exit_order_id is None
                    and max(quote.mark_price, quote.best_bid) >= lot.target_sell_price_usd * Decimal("0.94")
                )
                if should_place_fixed:
                    decision = select_sell_quote(lot.target_sell_price_usd, quote, book, product.tick_size)
                    plan.sell_actions.append(
                        SellAction(lot.lot_id, decision, lot.remaining_contracts, "PLACE_RESTING_PROFIT_SELL")
                    )

    has_active_buy = (
        bot.active_buy_exchange_oid is not None
        or bot.active_buy_client_oid is not None
        or len(bot.active_buy_orders) > 0
    )

    # 2. Check Upper Buy Limit (max_buy_price_usd)
    if bot.max_buy_price_usd is not None and quote.ltp > bot.max_buy_price_usd:
        plan.new_status = BotStatus.UPPER_LIMIT_SELL_ONLY
        plan.cancel_active_buy = has_active_buy
        return plan

    # 3. Rally Trailing when flat (0 holdings; or in PROFIT_FLOOR_LOTS when all lots sit strictly above market)
    capped_ltp = min(quote.ltp, bot.max_buy_price_usd) if bot.max_buy_price_usd else quote.ltp
    flat_around_market = (not active_lots) or (
        cfg.strategy_mode != "RECORDED_POINT_GRID"
        and all(l.entry_price_usd > capped_ltp and l.target_sell_price_usd > capped_ltp for l in active_lots)
    )
    if flat_around_market and cfg.rally_trail_when_flat and capped_ltp > bot.center_point_usd:
        if cfg.strategy_mode == "RECORDED_POINT_GRID":
            step_qty = _step_batch_qty(bot, bot.center_point_usd, product)
            next_jump_up = _step_sell_price(bot, bot.center_point_usd, step_qty, product)
            if next_jump_up > bot.center_point_usd and capped_ltp >= next_jump_up:
                plan.promote_center_to = min(next_jump_up, capped_ltp)
                plan.promote_action_type = "RALLY_TRAIL"
        else:
            debounce = bot.center_point_usd * cfg.trail_order_debounce_pct
            if (capped_ltp - bot.center_point_usd) >= max(product.tick_size * Decimal("2"), debounce):
                plan.promote_center_to = capped_ltp
                plan.promote_action_type = "RALLY_TRAIL"

    effective_center = plan.promote_center_to or bot.center_point_usd
    candidate_buy = compute_next_buy_price(bot, active_lots, product.tick_size, override_center=effective_center)
    if candidate_buy is None:
        plan.new_status = BotStatus.UPPER_LIMIT_SELL_ONLY
        plan.cancel_active_buy = has_active_buy
        return plan

    # 4. Compute Lot Contract Qty & Required Margin
    planned_contracts = calc_order_contracts(
        cfg.order_size_mode,
        cfg.order_size_value,
        candidate_buy,
        product.contract_value,
        bot.inr_conversion_rate,
        cfg.leverage,
    )
    required_margin_inr = calc_slot_margin_inr(
        candidate_buy,
        planned_contracts,
        product.contract_value,
        cfg.leverage,
        bot.inr_conversion_rate,
        product.taker_commission_rate,
        cfg.gst_rate,
    )
    usable_inr = compute_usable_inr_budget(bot, wallet_available_inr)

    has_live_open_buys = any(b.exchange_order_id and b.state == "open" for b in bot.active_buy_orders)
    if cfg.buy_until_funds_exhausted and usable_inr < required_margin_inr and not has_live_open_buys:
        plan.funds_exhausted = True
        plan.new_status = BotStatus.FUNDS_EXHAUSTED_HOLDING
        plan.cancel_active_buy = has_active_buy
        return plan

    # 5. Evaluate safeguards without ever bulk-cancelling resting Buys on brief spread/mark noise
    is_immediate_dip = quote.best_ask <= candidate_buy or quote.ltp <= candidate_buy
    verdict = evaluate_buy_safeguards(
        bot=bot,
        candidate_buy_price=candidate_buy,
        planned_contracts=planned_contracts,
        open_lots=active_lots,
        quote=quote,
        book=book,
        product=product,
        now=now,
        is_resting_placement=not is_immediate_dip,
    )
    plan.safeguard_verdict = verdict
    if not verdict.allowed:
        if verdict.override_status is not None:
            plan.new_status = verdict.override_status
        if verdict.reason == "ABOVE_UPPER_BUY_LIMIT":
            plan.cancel_active_buy = has_active_buy
        return plan

    # 6. Smart Bid/Ask Order Quote Selection
    decision = select_buy_quote(
        target_buy_price=candidate_buy,
        quote=quote,
        book=book,
        tick_size=product.tick_size,
        mode=cfg.quote_intelligence_mode,
        max_spread_bps=cfg.max_spread_bps,
    )
    plan.buy_intent = BuyIntent(
        target_buy_price=candidate_buy,
        decision=decision,
        contracts=planned_contracts,
        required_margin_inr=required_margin_inr,
        is_resting_placement=not is_immediate_dip,
    )
    return plan


def apply_buy_fill(
    bot: BotDocument,
    open_lots: list[PositionLot],
    fill_price_usd: Decimal,
    filled_contracts: int,
    fee_inr: Decimal,
    gst_inr: Decimal,
    product: ProductSpec,
    quote: MarketQuote,
    order_id: str | None,
    client_order_id: str | None,
    now: datetime,
    is_partial: bool = False,
) -> tuple[PositionLot, ExecutionPoint]:
    """
    Record a buy execution (full OR partial), mint a Virtual Lot, compute its profit-only sell target,
    update Recorded Center Point C = fill_price_usd, and compute new Next Buy.
    """
    prev_center = bot.center_point_usd
    bot.sequence_counter += 1
    seq = bot.sequence_counter
    cfg = bot.strategy_config

    target_sell = calc_target_sell_price(
        entry_price_usd=fill_price_usd,
        sell_profit_pct=cfg.sell_profit_pct,
        tick_size=product.tick_size,
        contract_value=product.contract_value,
        contracts=filled_contracts,
        entry_fee_inr=fee_inr,
        entry_gst_inr=gst_inr,
        accrued_funding_inr=ZERO,
        inr_rate=bot.inr_conversion_rate,
        exit_maker_rate=product.maker_commission_rate,
        gst_rate=cfg.gst_rate,
        tp_mode=cfg.tp_mode,
    )

    lot = PositionLot(
        lot_id=f"lot_{bot.bot_id}_{seq:04d}",
        bot_id=bot.bot_id,
        user_id=bot.user_id,
        sequence_no=seq,
        environment=bot.environment,
        symbol=bot.symbol,
        product_id=bot.product_id,
        contract_value=product.contract_value,
        center_before_entry_usd=prev_center,
        entry_order_id=order_id,
        entry_client_oid=client_order_id,
        bid_at_entry=quote.best_bid,
        ask_at_entry=quote.best_ask,
        entry_price_usd=fill_price_usd,
        contracts=filled_contracts,
        remaining_contracts=filled_contracts,
        target_sell_price_usd=target_sell,
        entry_fee_inr=fee_inr,
        entry_gst_inr=gst_inr,
        chart_line={
            "visible": True,
            "entry_line_color": "#059669",
            "tp_line_color": "#D97706",
            "label": f"LOT #{seq} (+{filled_contracts}) @ ${fill_price_usd}",
        },
        status=LotStatus.OPEN_ACTIVE,
        opened_at=now,
        updated_at=now,
    )
    open_lots.append(lot)

    # Update Center Point atomically only once the full order completes so partial fills never cancel/desync active rungs
    if not is_partial:
        bot.center_point_usd = fill_price_usd
        bot.active_buy_client_oid = None
        bot.active_buy_exchange_oid = None
        bot.active_buy_order_price_usd = None
    bot.last_buy_at = now
    bot.cooldown_until = None
    bot.active_sell_trailing_peak_usd = None

    # Price improvement saved vs target next_buy_price_usd
    if bot.next_buy_price_usd and fill_price_usd < bot.next_buy_price_usd:
        saved_usd = (bot.next_buy_price_usd - fill_price_usd) * Decimal(filled_contracts) * product.contract_value
        bot.stats_inr.price_improvement_saved_inr += (saved_usd * bot.inr_conversion_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    bot.stats_inr.total_buys_executed += 1
    bot.stats_inr.total_fees_inr += fee_inr
    bot.stats_inr.total_gst_inr += gst_inr

    recompute_exchange_position_summary(bot, open_lots, product)
    if cfg.strategy_mode == "RECORDED_POINT_GRID" and not is_partial:
        shift_window_on_buy_fill(bot, prev_center, fill_price_usd, open_lots, order_id, client_order_id, product)
    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
    bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
    bot.status = BotStatus.HOLDING_ACTIVE
    bot.updated_at = now

    exec_point = ExecutionPoint(
        event_id=f"exec_{uuid4().hex[:10]}",
        bot_id=bot.bot_id,
        user_id=bot.user_id,
        lot_id=lot.lot_id,
        action="ADD_LONG",
        contracts_delta=filled_contracts,
        net_contracts_after=bot.exchange_net_position.net_contracts,
        execution_price_usd=fill_price_usd,
        prev_center_usd=prev_center,
        new_center_usd=bot.center_point_usd,
        next_buy_after_usd=bot.next_buy_price_usd,
        next_sell_after_usd=bot.next_sell_price_usd,
        executed_at=now,
    )
    return lot, exec_point


def _deduct_lot_slice(
    lot: PositionLot,
    exit_price_usd: Decimal,
    contracts_to_close: int,
    exit_fee_slice: Decimal,
    exit_gst_slice: Decimal,
    product: ProductSpec,
    inr_rate: Decimal,
    now: datetime,
    is_manual_override: bool,
) -> tuple[int, Decimal]:
    """Deduct up to lot.remaining_contracts from a single Virtual Lot and return (closed_qty, net_pnl_inr)."""
    actual_sold = min(contracts_to_close, lot.remaining_contracts)
    if actual_sold <= 0:
        return 0, ZERO

    ratio = Decimal(actual_sold) / Decimal(max(1, lot.contracts))
    alloc_entry_fee = (lot.entry_fee_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    alloc_entry_gst = (lot.entry_gst_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    alloc_funding = (lot.accrued_funding_inr * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    _, net_pnl_inr = calc_lot_net_pnl_inr(
        entry_price_usd=lot.entry_price_usd,
        exit_price_usd=exit_price_usd,
        contracts=actual_sold,
        contract_value=product.contract_value,
        inr_rate=inr_rate,
        entry_fee_inr=alloc_entry_fee,
        entry_gst_inr=alloc_entry_gst,
        exit_fee_inr=exit_fee_slice,
        exit_gst_inr=exit_gst_slice,
        accrued_funding_inr=alloc_funding,
    )

    lot.remaining_contracts -= actual_sold
    lot.exit_fee_inr += exit_fee_slice
    lot.exit_gst_inr += exit_gst_slice
    lot.net_realized_pnl_inr += net_pnl_inr
    lot.actual_exit_price_usd = exit_price_usd
    lot.updated_at = now

    if lot.remaining_contracts <= 0:
        lot.remaining_contracts = 0
        lot.status = LotStatus.MANUAL_CLOSED if is_manual_override else LotStatus.CLOSED_PROFIT
        lot.closed_at = now
        lot.chart_line["visible"] = False

    return actual_sold, net_pnl_inr


def apply_recorded_grid_sell_fill(
    bot: BotDocument,
    open_lots: list[PositionLot],
    exit_price_usd: Decimal,
    sold_contracts: int,
    fee_inr: Decimal,
    gst_inr: Decimal,
    product: ProductSpec,
    now: datetime,
    is_partial: bool = False,
    is_manual_override: bool = False,
    order_id: str | None = None,
    client_order_id: str | None = None,
) -> tuple[list[PositionLot], ExecutionPoint]:
    """
    Record a jump-sell execution under RECORDED_POINT_GRID:
    Closes contracts starting from lowest-entry/most-recent lots, sets Center Point C = exit_price_usd,
    shifts active_sell_orders up (replenishing up to 5 if holdings allow), and places B1 at prev_center.
    """
    prev_center = bot.center_point_usd
    remaining_to_sell = sold_contracts
    modified_lots: list[PositionLot] = []
    total_sold = 0
    total_pnl_inr = ZERO

    # Close lowest-entry holdings first (breaking ties with non-adopted) so cheap inventory keeps S1..S5 tight around C
    ordered = sorted(
        (l for l in open_lots if l.remaining_contracts > 0),
        key=lambda l: (l.entry_price_usd, 1 if l.is_adopted else 0, -l.sequence_no),
    )
    for lot in ordered:
        if remaining_to_sell <= 0:
            break
        take = min(remaining_to_sell, lot.remaining_contracts)
        share = Decimal(take) / Decimal(max(1, sold_contracts))
        fee_slice = (fee_inr * share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        gst_slice = (gst_inr * share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        closed_qty, lot_pnl = _deduct_lot_slice(
            lot, exit_price_usd, take, fee_slice, gst_slice, product, bot.inr_conversion_rate, now, is_manual_override
        )
        if closed_qty > 0:
            remaining_to_sell -= closed_qty
            total_sold += closed_qty
            total_pnl_inr += lot_pnl
            modified_lots.append(lot)

    if not is_partial:
        bot.center_point_usd = exit_price_usd
        bot.active_sell_client_oid = None
        bot.active_sell_exchange_oid = None
        bot.active_sell_order_price_usd = None
        bot.active_sell_order_size = 0
    bot.active_sell_trailing_peak_usd = None

    bot.stats_inr.total_sells_completed += 1
    bot.stats_inr.total_fees_inr += fee_inr
    bot.stats_inr.total_gst_inr += gst_inr
    bot.stats_inr.net_realized_pnl_inr += total_pnl_inr

    recompute_exchange_position_summary(bot, open_lots, product)
    if not is_partial:
        shift_window_on_sell_fill(
            bot, prev_center, exit_price_usd, open_lots, order_id, client_order_id, product
        )
    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
    bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)

    if bot.exchange_net_position.net_contracts == 0:
        bot.status = BotStatus.ARMED_FLAT
    elif bot.status == BotStatus.FUNDS_EXHAUSTED_HOLDING:
        bot.status = BotStatus.HOLDING_ACTIVE
        bot.margin_state_inr.funds_exhausted = False
    bot.updated_at = now

    ep = ExecutionPoint(
        event_id=f"exec_{uuid4().hex[:10]}",
        bot_id=bot.bot_id,
        user_id=bot.user_id,
        lot_id=modified_lots[0].lot_id if modified_lots else None,
        action="SUBTRACT_PROFIT",
        contracts_delta=-total_sold,
        net_contracts_after=bot.exchange_net_position.net_contracts,
        execution_price_usd=exit_price_usd,
        prev_center_usd=prev_center,
        new_center_usd=bot.center_point_usd,
        next_buy_after_usd=bot.next_buy_price_usd,
        next_sell_after_usd=bot.next_sell_price_usd,
        net_pnl_inr=total_pnl_inr,
        executed_at=now,
    )
    return modified_lots, ep


def apply_sell_fill(
    bot: BotDocument,
    open_lots: list[PositionLot],
    lot: PositionLot,
    exit_price_usd: Decimal,
    sold_contracts: int,
    fee_inr: Decimal,
    gst_inr: Decimal,
    product: ProductSpec,
    now: datetime,
    is_manual_override: bool = False,
) -> ExecutionPoint:
    """
    Record a single-lot sell execution subtracting contracts from Delta's net position,
    log true per-lot INR net profit, update Center Point C = exit_price_usd,
    and reset Next Buy & Next Sell around C.
    """
    prev_center = bot.center_point_usd
    actual_sold, net_pnl_inr = _deduct_lot_slice(
        lot, exit_price_usd, sold_contracts, fee_inr, gst_inr, product, bot.inr_conversion_rate, now, is_manual_override
    )

    bot.center_point_usd = exit_price_usd
    bot.active_sell_trailing_peak_usd = None
    bot.stats_inr.total_sells_completed += 1
    bot.stats_inr.total_fees_inr += fee_inr
    bot.stats_inr.total_gst_inr += gst_inr
    bot.stats_inr.net_realized_pnl_inr += net_pnl_inr

    recompute_exchange_position_summary(bot, open_lots, product)
    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
    bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)

    if bot.exchange_net_position.net_contracts == 0:
        bot.status = BotStatus.ARMED_FLAT
    elif bot.status == BotStatus.FUNDS_EXHAUSTED_HOLDING:
        bot.status = BotStatus.HOLDING_ACTIVE
        bot.margin_state_inr.funds_exhausted = False

    bot.updated_at = now

    return ExecutionPoint(
        event_id=f"exec_{uuid4().hex[:10]}",
        bot_id=bot.bot_id,
        user_id=bot.user_id,
        lot_id=lot.lot_id,
        action="SUBTRACT_PROFIT",
        contracts_delta=-actual_sold,
        net_contracts_after=bot.exchange_net_position.net_contracts,
        execution_price_usd=exit_price_usd,
        prev_center_usd=prev_center,
        new_center_usd=bot.center_point_usd,
        next_buy_after_usd=bot.next_buy_price_usd,
        next_sell_after_usd=bot.next_sell_price_usd,
        net_pnl_inr=net_pnl_inr,
        executed_at=now,
    )
