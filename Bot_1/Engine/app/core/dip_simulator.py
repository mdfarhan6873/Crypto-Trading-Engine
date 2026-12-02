"""Pre-flight Dip-to-Exhaustion Simulation Table, Target-Crash Lot Sizing & Funding Runway."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

from app.models.domain import ProductSpec, StrategyConfig
from app.utils.decimal_math import (
    DEFAULT_INR_RATE,
    ONE,
    ZERO,
    calc_estimated_liquidation_price,
    calc_order_contracts,
    calc_slot_margin_inr,
    calc_target_sell_price,
    decimal_str,
    floor_to_tick,
)


@dataclass
class DipStepRow:
    step: int
    trigger_price_usd: Decimal
    contracts_added: int
    batch_margin_inr: Decimal
    units_held: int
    total_capital_used_inr: Decimal
    next_buy_usd: Decimal
    next_sell_usd: Decimal
    blended_avg_usd: Decimal
    est_liquidation_usd: Decimal
    drawdown_pct: Decimal


def suggest_lot_contracts_for_crash(
    budget_inr: Decimal,
    start_price_usd: Decimal,
    buy_dip_pct: Decimal,
    target_crash_pct: Decimal,
    leverage: int,
    product: ProductSpec,
    inr_rate: Decimal = DEFAULT_INR_RATE,
) -> int:
    """Compute optimal contracts per dip to cover target_crash_pct without leaving capital idle."""
    if budget_inr <= ZERO or start_price_usd <= ZERO or buy_dip_pct <= ZERO:
        return 1
    dip_f = float(buy_dip_pct)
    crash_f = min(0.95, max(0.05, float(target_crash_pct)))
    k_steps = max(1, int(math.floor(math.log(1.0 - crash_f) / math.log(1.0 - dip_f))))

    r = ONE - buy_dip_pct
    geo_sum = (r * (ONE - (r ** k_steps))) / buy_dip_pct
    denom = inr_rate * start_price_usd * product.contract_value * geo_sum
    if denom <= ZERO:
        return 1
    raw_q = (budget_inr * Decimal(max(1, leverage))) / denom
    return max(1, int(raw_q.to_integral_value(rounding=ROUND_FLOOR)))


def simulate_dip_ladder(
    start_price_usd: Decimal,
    wallet_inr: Decimal,
    cfg: StrategyConfig,
    product: ProductSpec,
    inr_rate: Decimal = DEFAULT_INR_RATE,
    max_buy_price_usd: Decimal | None = None,
    assumed_funding_rate_8h: Decimal = Decimal("0.0001"),
    max_rows: int = 120,
) -> dict:
    """
    Generate the exact Step-by-Step Dip-to-Exhaustion Simulation Table.
    Accounts for initial margin + fee buffer + unrealized drawdown when computing exhaustion point.
    """
    usable_budget = wallet_inr * (ONE - cfg.funding_cushion_pct)
    if cfg.margin_budget_mode == "PER_BOT_CAP" and cfg.max_bot_margin_inr is not None:
        usable_budget = min(usable_budget, cfg.max_bot_margin_inr)

    rows: list[DipStepRow] = []
    current_center = min(start_price_usd, max_buy_price_usd) if max_buy_price_usd else start_price_usd
    total_capital_used = ZERO
    total_contracts = 0
    weighted_entry_sum = ZERO

    for step in range(1, max_rows + 1):
        dip = cfg.buy_dip_pct
        if cfg.crash_step_widening:
            if step > 30:
                dip *= Decimal("2.0")
            elif step > 15:
                dip *= Decimal("1.5")

        trigger_price = floor_to_tick(current_center * (ONE - dip), product.tick_size)
        if trigger_price <= product.tick_size:
            break
        if cfg.max_open_lots is not None and step > cfg.max_open_lots:
            break

        qty = calc_order_contracts(
            cfg.order_size_mode,
            cfg.order_size_value,
            trigger_price,
            product.contract_value,
            inr_rate,
            cfg.leverage,
        )
        batch_cost_inr = calc_slot_margin_inr(
            trigger_price,
            qty,
            product.contract_value,
            cfg.leverage,
            inr_rate,
            product.taker_commission_rate,
            cfg.gst_rate,
        )

        # In leveraged futures (>1x), unrealized PnL on existing open positions reduces free wallet equity!
        unrealized_loss_inr = ZERO
        if total_contracts > 0:
            blended_prev = weighted_entry_sum / Decimal(total_contracts)
            if trigger_price < blended_prev:
                unrealized_loss_inr = (
                    (blended_prev - trigger_price) * Decimal(total_contracts) * product.contract_value * inr_rate
                )

        effective_equity_remaining = usable_budget - total_capital_used - unrealized_loss_inr
        if cfg.buy_until_funds_exhausted and effective_equity_remaining < batch_cost_inr:
            break

        total_capital_used += batch_cost_inr
        total_contracts += qty
        weighted_entry_sum += trigger_price * Decimal(qty)
        blended_avg = (weighted_entry_sum / Decimal(total_contracts)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        extra_cushion = max(ZERO, wallet_inr - total_capital_used)
        liq_price = calc_estimated_liquidation_price(
            blended_avg_entry_usd=blended_avg,
            leverage=cfg.leverage,
            extra_wallet_buffer_inr=extra_cushion,
            total_contracts=total_contracts,
            contract_value=product.contract_value,
            inr_rate=inr_rate,
            mmr=product.maintenance_margin,
        )
        next_buy = floor_to_tick(trigger_price * (ONE - dip), product.tick_size)
        next_sell = calc_target_sell_price(
            entry_price_usd=trigger_price,
            sell_profit_pct=cfg.sell_profit_pct,
            tick_size=product.tick_size,
            contract_value=product.contract_value,
            contracts=qty,
            inr_rate=inr_rate,
            exit_maker_rate=product.maker_commission_rate,
            gst_rate=cfg.gst_rate,
            tp_mode=cfg.tp_mode,
        )
        drawdown_pct = (((start_price_usd - trigger_price) / start_price_usd) * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        rows.append(
            DipStepRow(
                step=step,
                trigger_price_usd=trigger_price,
                contracts_added=qty,
                batch_margin_inr=batch_cost_inr,
                units_held=total_contracts,
                total_capital_used_inr=total_capital_used,
                next_buy_usd=next_buy,
                next_sell_usd=next_sell,
                blended_avg_usd=blended_avg,
                est_liquidation_usd=liq_price,
                drawdown_pct=drawdown_pct,
            )
        )
        current_center = trigger_price

    # Estimate funding runway in days if holding full exhausted exposure
    cushion_inr = max(ZERO, wallet_inr - total_capital_used)
    funding_runway_days = None
    if total_contracts > 0 and assumed_funding_rate_8h > ZERO:
        full_notional_inr = weighted_entry_sum * product.contract_value * inr_rate
        daily_funding_inr = full_notional_inr * assumed_funding_rate_8h * Decimal("3")
        if daily_funding_inr > ZERO:
            funding_runway_days = int((cushion_inr / daily_funding_inr).to_integral_value(rounding=ROUND_FLOOR))

    first_trigger = floor_to_tick(
        (min(start_price_usd, max_buy_price_usd) if max_buy_price_usd else start_price_usd) * (ONE - cfg.buy_dip_pct),
        product.tick_size,
    )
    first_qty = calc_order_contracts(
        cfg.order_size_mode, cfg.order_size_value, max(product.tick_size, first_trigger),
        product.contract_value, inr_rate, cfg.leverage,
    )
    first_step_cost = calc_slot_margin_inr(
        max(product.tick_size, first_trigger),
        first_qty,
        product.contract_value,
        cfg.leverage,
        inr_rate,
        product.taker_commission_rate,
        cfg.gst_rate,
    )
    diagnostic_note: str | None = None
    if not rows and usable_budget < first_step_cost:
        diagnostic_note = (
            f"Usable budget ₹{decimal_str(usable_budget)} is below 1-step margin ₹{decimal_str(first_step_cost)} "
            f"(increase Leverage ≥ 2x or raise Budget)."
        )

    exhaustion_price = rows[-1].trigger_price_usd if rows else start_price_usd
    final_liq = rows[-1].est_liquidation_usd if rows else ZERO
    max_crash_pct = rows[-1].drawdown_pct if rows else ZERO

    return {
        "symbol": product.symbol,
        "start_price_usd": decimal_str(start_price_usd),
        "usable_budget_inr": decimal_str(usable_budget),
        "funding_cushion_inr": decimal_str(wallet_inr - usable_budget),
        "min_step_cost_inr": decimal_str(first_step_cost),
        "diagnostic_note": diagnostic_note,
        "max_steps_affordable": len(rows),
        "exhaustion_price_usd": decimal_str(exhaustion_price),
        "max_crash_covered_pct": decimal_str(max_crash_pct),
        "est_liquidation_at_exhaustion_usd": decimal_str(final_liq),
        "funding_runway_days_at_full_load": funding_runway_days,
        "suggested_lot_for_30pct_crash": suggest_lot_contracts_for_crash(
            usable_budget, start_price_usd, cfg.buy_dip_pct, Decimal("0.30"), cfg.leverage, product, inr_rate
        ),
        "suggested_lot_for_50pct_crash": suggest_lot_contracts_for_crash(
            usable_budget, start_price_usd, cfg.buy_dip_pct, Decimal("0.50"), cfg.leverage, product, inr_rate
        ),
        "steps": [
            {
                "step": r.step,
                "trigger_price_usd": decimal_str(r.trigger_price_usd),
                "contracts_added": r.contracts_added,
                "batch_margin_inr": decimal_str(r.batch_margin_inr),
                "units_held": r.units_held,
                "total_capital_used_inr": decimal_str(r.total_capital_used_inr),
                "next_buy_usd": decimal_str(r.next_buy_usd),
                "next_sell_usd": decimal_str(r.next_sell_usd),
                "blended_avg_usd": decimal_str(r.blended_avg_usd),
                "est_liquidation_usd": decimal_str(r.est_liquidation_usd),
                "drawdown_pct": decimal_str(r.drawdown_pct),
            }
            for r in rows
        ],
    }
