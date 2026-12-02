"""Historical Delta India Candle Strategy Backtester."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from app.core.center_engine import (
    apply_buy_fill,
    apply_recorded_grid_sell_fill,
    apply_sell_fill,
    compute_next_buy_price,
    compute_next_sell_price,
    compute_usable_inr_budget,
)
from app.models.domain import (
    BotDocument,
    EnvironmentProfile,
    MarketQuote,
    PositionLot,
    ProductSpec,
    StrategyConfig,
)
from app.utils.decimal_math import (
    DEFAULT_INR_RATE,
    ONE,
    ZERO,
    calc_order_contracts,
    calc_slot_margin_inr,
    decimal_str,
    to_decimal,
)


@dataclass
class CandleBar:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def run_backtest(
    candles: list[dict[str, Any]],
    product: ProductSpec,
    cfg: StrategyConfig,
    wallet_inr: Decimal,
    inr_rate: Decimal = DEFAULT_INR_RATE,
    max_buy_price_usd: Decimal | None = None,
    assumed_funding_rate_8h: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """
    Replay Dynamic Center-Point Long strategy over historical OHLC candles.
    Supports both RECORDED_POINT_GRID (single active sell around C) and PROFIT_FLOOR_LOTS,
    with Maker+18% GST fees, Upper Buy Limit, and Trailing TP floor.
    """
    if not candles:
        raise ValueError("Cannot run backtest with empty candle list.")

    bars: list[CandleBar] = []
    for c in candles:
        ts_val = c.get("time") or c.get("ts") or 0
        if isinstance(ts_val, (int, float)):
            dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
        bars.append(
            CandleBar(
                ts=dt,
                open=to_decimal(c["open"]),
                high=to_decimal(c["high"]),
                low=to_decimal(c["low"]),
                close=to_decimal(c["close"]),
            )
        )

    start_price = bars[0].open
    bot = BotDocument(
        bot_id=f"bt_{uuid4().hex[:8]}",
        name=f"Backtest {product.symbol}",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol=product.symbol,
        product_id=product.product_id,
        inr_conversion_rate=inr_rate,
        initial_start_ltp_usd=start_price,
        max_buy_price_usd=max_buy_price_usd,
        center_point_usd=min(start_price, max_buy_price_usd) if max_buy_price_usd else start_price,
        strategy_config=cfg,
        created_at=bars[0].ts,
        updated_at=bars[0].ts,
    )
    open_lots: list[PositionLot] = []
    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)

    # Pre-check minimum 1-step margin cost vs usable wallet
    first_buy_px = bot.next_buy_price_usd or start_price
    first_qty = calc_order_contracts(
        cfg.order_size_mode, cfg.order_size_value, first_buy_px, product.contract_value, inr_rate, cfg.leverage
    )
    first_step_cost_inr = calc_slot_margin_inr(
        first_buy_px,
        first_qty,
        product.contract_value,
        cfg.leverage,
        inr_rate,
        product.taker_commission_rate,
        cfg.gst_rate,
    )

    free_inr = wallet_inr
    max_open_lots = 0
    max_capital_used_inr = ZERO
    max_unrealized_dd_inr = ZERO
    last_funding_ts = bars[0].ts
    equity_curve: list[dict[str, Any]] = []

    for bar in bars:
        if (bar.ts - last_funding_ts).total_seconds() >= 8 * 3600:
            last_funding_ts = bar.ts
            for lot in open_lots:
                if lot.remaining_contracts > 0:
                    notional_inr = bar.close * Decimal(lot.remaining_contracts) * product.contract_value * inr_rate
                    fund_inr = (notional_inr * assumed_funding_rate_8h).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    lot.accrued_funding_inr += fund_inr
                    bot.stats_inr.total_funding_inr += fund_inr
                    free_inr -= fund_inr

        path = (
            [bar.open, bar.low, bar.high, bar.close]
            if bar.close >= bar.open
            else [bar.open, bar.high, bar.low, bar.close]
        )

        for px in path:
            quote = MarketQuote(
                symbol=product.symbol,
                ltp=px,
                mark_price=px,
                best_bid=px,
                best_ask=px + product.tick_size,
                funding_rate_8h=assumed_funding_rate_8h,
                ts=bar.ts,
            )

            # 1) Check open lot exits
            if cfg.strategy_mode == "RECORDED_POINT_GRID":
                for _ in range(5):
                    active_lots = [l for l in open_lots if l.remaining_contracts > 0]
                    if not active_lots:
                        break
                    grid_sell_target = compute_next_sell_price(bot, active_lots, product)
                    if grid_sell_target is None:
                        break
                    should_sell = False
                    if cfg.exit_mode == "TRAILING_TP_FLOOR":
                        if px >= grid_sell_target:
                            bot.active_sell_trailing_peak_usd = max(
                                bot.active_sell_trailing_peak_usd or ZERO, px
                            )
                            if px <= bot.active_sell_trailing_peak_usd * (ONE - cfg.trailing_tp_callback_pct):
                                should_sell = True
                    elif px >= grid_sell_target:
                        should_sell = True

                    if not should_sell:
                        break

                    total_held = sum(l.remaining_contracts for l in active_lots)
                    sell_qty = min(
                        total_held,
                        max(
                            1,
                            calc_order_contracts(
                                cfg.order_size_mode,
                                cfg.order_size_value,
                                bot.center_point_usd,
                                product.contract_value,
                                inr_rate,
                                cfg.leverage,
                            ),
                        ),
                    )
                    sell_px = max(grid_sell_target, px)
                    notional_inr = sell_px * Decimal(sell_qty) * product.contract_value * inr_rate
                    base_fee = (notional_inr * product.maker_commission_rate).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    gst = (base_fee * cfg.gst_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    prev_used = bot.margin_state_inr.used_margin_inr
                    _, ep = apply_recorded_grid_sell_fill(
                        bot, open_lots, sell_px, sell_qty, base_fee, gst, product, bar.ts
                    )
                    released_margin = max(ZERO, prev_used - bot.margin_state_inr.used_margin_inr)
                    free_inr += released_margin + (ep.net_pnl_inr or ZERO)
            else:
                active_lots = sorted(
                    (l for l in open_lots if l.remaining_contracts > 0),
                    key=lambda x: x.target_sell_price_usd,
                )
                for lot in active_lots:
                    should_sell = False
                    if cfg.exit_mode == "TRAILING_TP_FLOOR":
                        if px >= lot.target_sell_price_usd:
                            lot.trailing_peak_usd = max(lot.trailing_peak_usd or ZERO, px)
                            if px <= lot.trailing_peak_usd * (ONE - cfg.trailing_tp_callback_pct):
                                should_sell = True
                    elif px >= lot.target_sell_price_usd:
                        should_sell = True

                    if should_sell:
                        sell_px = max(lot.target_sell_price_usd, px)
                        notional_inr = (
                            sell_px * Decimal(lot.remaining_contracts) * product.contract_value * inr_rate
                        )
                        base_fee = (notional_inr * product.maker_commission_rate).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        gst = (base_fee * cfg.gst_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        prev_used = bot.margin_state_inr.used_margin_inr
                        ep = apply_sell_fill(
                            bot,
                            open_lots,
                            lot,
                            sell_px,
                            lot.remaining_contracts,
                            base_fee,
                            gst,
                            product,
                            bar.ts,
                        )
                        released_margin = max(ZERO, prev_used - bot.margin_state_inr.used_margin_inr)
                        free_inr += released_margin + (ep.net_pnl_inr or ZERO)

            # 2) Step C up by +Jump% ONLY when flat (0 open lots) & below upper ceiling
            active_after_sell = [l for l in open_lots if l.remaining_contracts > 0]
            if not active_after_sell and cfg.rally_trail_when_flat and px > bot.center_point_usd:
                capped = min(px, max_buy_price_usd) if max_buy_price_usd else px
                from app.core.center_engine import _step_batch_qty, _step_sell_price
                step_qty = _step_batch_qty(bot, bot.center_point_usd, product)
                next_jump_up = _step_sell_price(bot, bot.center_point_usd, step_qty, product)
                if next_jump_up > bot.center_point_usd and capped >= next_jump_up:
                    bot.center_point_usd = min(next_jump_up, capped)
                    bot.next_buy_price_usd = compute_next_buy_price(bot, active_after_sell, product.tick_size)

            # 3) Check dip buy triggers (respecting Upper Limit & INR Balance)
            if max_buy_price_usd is not None and px > max_buy_price_usd:
                continue

            for _ in range(5):
                next_buy = bot.next_buy_price_usd
                if next_buy is None or px > next_buy:
                    break
                qty = calc_order_contracts(
                    cfg.order_size_mode, cfg.order_size_value, next_buy, product.contract_value, inr_rate, cfg.leverage
                )
                req_margin = calc_slot_margin_inr(
                    next_buy,
                    qty,
                    product.contract_value,
                    cfg.leverage,
                    inr_rate,
                    product.taker_commission_rate,
                    cfg.gst_rate,
                )
                usable = compute_usable_inr_budget(bot, free_inr)
                if cfg.buy_until_funds_exhausted and usable < req_margin:
                    break

                notional_inr = next_buy * Decimal(qty) * product.contract_value * inr_rate
                base_fee = (notional_inr * product.maker_commission_rate).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                gst = (base_fee * cfg.gst_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                prev_used = bot.margin_state_inr.used_margin_inr
                apply_buy_fill(
                    bot, open_lots, next_buy, qty, base_fee, gst, product, quote, None, None, bar.ts
                )
                added_margin = bot.margin_state_inr.used_margin_inr - prev_used
                free_inr -= added_margin + base_fee + gst

        active_now = [l for l in open_lots if l.remaining_contracts > 0]
        max_open_lots = max(max_open_lots, len(active_now))
        max_capital_used_inr = max(max_capital_used_inr, bot.margin_state_inr.used_margin_inr)
        unrealized_inr = sum(
            (bar.close - l.entry_price_usd) * Decimal(l.remaining_contracts) * product.contract_value * inr_rate
            for l in active_now
        )
        if unrealized_inr < ZERO:
            max_unrealized_dd_inr = max(max_unrealized_dd_inr, abs(unrealized_inr))

        if (
            len(equity_curve) == 0
            or (bar.ts - datetime.fromisoformat(equity_curve[-1]["ts"])).total_seconds() >= 3600
        ):
            equity_curve.append(
                {
                    "ts": bar.ts.isoformat(),
                    "equity_inr": decimal_str(wallet_inr + bot.stats_inr.net_realized_pnl_inr + unrealized_inr),
                    "realized_inr": decimal_str(bot.stats_inr.net_realized_pnl_inr),
                    "open_lots": len(active_now),
                }
            )

    duration_days = max(Decimal("1"), Decimal((bars[-1].ts - bars[0].ts).total_seconds()) / Decimal("86400"))
    safe_wallet = max(Decimal("1"), wallet_inr)
    roi_pct = ((bot.stats_inr.net_realized_pnl_inr / safe_wallet) * Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    apr_pct = ((roi_pct / duration_days) * Decimal("365")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cap_util_pct = ((max_capital_used_inr / safe_wallet) * Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    diagnostic_note: str | None = None
    usable_start = compute_usable_inr_budget(bot, wallet_inr)
    if bot.stats_inr.total_buys_executed == 0:
        if usable_start < first_step_cost_inr:
            diagnostic_note = (
                f"Budget ₹{decimal_str(usable_start)} usable is below 1-step margin ₹{decimal_str(first_step_cost_inr)} "
                f"(increase Leverage ≥ 2x or raise Budget)."
            )
        else:
            diagnostic_note = "No dip trigger reached within historical candle range."

    return {
        "backtest_id": bot.bot_id,
        "symbol": product.symbol,
        "bars_replayed": len(bars),
        "duration_days": decimal_str(duration_days.quantize(Decimal("0.1"))),
        "total_buys": bot.stats_inr.total_buys_executed,
        "completed_profitable_sells": bot.stats_inr.total_sells_completed,
        "ending_open_lots": len([l for l in open_lots if l.remaining_contracts > 0]),
        "max_open_lots": max_open_lots,
        "net_realized_profit_inr": decimal_str(bot.stats_inr.net_realized_pnl_inr),
        "roi_pct": decimal_str(roi_pct),
        "annualized_apr_pct": decimal_str(apr_pct),
        "max_capital_deployed_inr": decimal_str(max_capital_used_inr),
        "capital_utilization_pct": decimal_str(cap_util_pct),
        "max_unrealized_drawdown_inr": decimal_str(max_unrealized_dd_inr.quantize(Decimal("0.01"))),
        "total_fees_inr": decimal_str(bot.stats_inr.total_fees_inr),
        "total_gst_inr": decimal_str(bot.stats_inr.total_gst_inr),
        "total_funding_inr": decimal_str(bot.stats_inr.total_funding_inr),
        "min_step_cost_inr": decimal_str(first_step_cost_inr),
        "diagnostic_note": diagnostic_note,
        "equity_curve": equity_curve[-120:],
    }
