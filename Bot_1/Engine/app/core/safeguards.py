"""Execution Safeguards for Bot_1 (cooldown removed for uninterrupted 24/7 dip capture)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.models.domain import (
    BotDocument,
    BotStatus,
    L2OrderBook,
    MarketQuote,
    PositionLot,
    ProductSpec,
)
from app.utils.decimal_math import ZERO, effective_min_open_gap_pct


@dataclass(frozen=True)
class SafeguardVerdict:
    """Result of evaluating all pre-buy safety checks."""

    allowed: bool
    reason: str | None = None
    override_status: BotStatus | None = None
    details: dict[str, Any] = field(default_factory=dict)


def evaluate_buy_safeguards(
    bot: BotDocument,
    candidate_buy_price: Decimal,
    planned_contracts: int,
    open_lots: list[PositionLot],
    quote: MarketQuote,
    book: L2OrderBook | None,
    product: ProductSpec,
    now: datetime,
    is_resting_placement: bool = False,
) -> SafeguardVerdict:
    """
    Evaluate pre-buy safety checks before adding a Long lot.
    Cooldowns are disabled so fast multi-dip moves and rebounds are never missed.
    Note: Safeguards NEVER block closing/selling open lots in profit!
    """
    cfg = bot.strategy_config
    guards = cfg.safeguards

    # Guard 0: Product operational check (halt before contract settlement/delisting)
    if product.trading_status.lower() != "operational":
        return SafeguardVerdict(
            False,
            f"PRODUCT_NOT_OPERATIONAL:{product.trading_status}",
            BotStatus.PAUSED,
            {"trading_status": product.trading_status},
        )

    # Guard 1: Upper Buy Limit (max_buy_price_usd)
    if bot.max_buy_price_usd is not None:
        if quote.ltp > bot.max_buy_price_usd or candidate_buy_price > bot.max_buy_price_usd:
            return SafeguardVerdict(
                False,
                "ABOVE_UPPER_BUY_LIMIT",
                BotStatus.UPPER_LIMIT_SELL_ONLY,
                {"ltp": str(quote.ltp), "max_buy_price_usd": str(bot.max_buy_price_usd)},
            )

    # Guard 2: Extreme 8h Funding Freeze
    if quote.funding_rate_8h > guards.max_funding_rate_8h_pause:
        return SafeguardVerdict(
            False,
            "EXTREME_POSITIVE_FUNDING_FREEZE",
            BotStatus.FUNDING_FREEZE,
            {
                "funding_rate_8h": str(quote.funding_rate_8h),
                "threshold": str(guards.max_funding_rate_8h_pause),
            },
        )

    # Guard 3: Anti-Clustering (PROFIT_FLOOR_LOTS mode only; RECORDED_POINT_GRID centers directly on C)
    if cfg.strategy_mode != "RECORDED_POINT_GRID":
        gap_threshold = effective_min_open_gap_pct(cfg.buy_dip_pct, cfg.min_open_gap_pct)
        if gap_threshold > ZERO and open_lots:
            for lot in open_lots:
                if lot.remaining_contracts <= 0:
                    continue
                gap_pct = abs(candidate_buy_price - lot.entry_price_usd) / lot.entry_price_usd
                if gap_pct < gap_threshold:
                    return SafeguardVerdict(
                        False,
                        "ANTI_CLUSTERING_TOO_CLOSE_TO_OPEN_LOT",
                        None,
                        {
                            "candidate_buy": str(candidate_buy_price),
                            "existing_lot": lot.lot_id,
                            "existing_entry": str(lot.entry_price_usd),
                            "gap_pct": str(gap_pct),
                            "threshold": str(gap_threshold),
                        },
                    )

    # For passive resting limit orders placed far below current market, skip transient tick guards
    if is_resting_placement and quote.best_ask > candidate_buy_price:
        return SafeguardVerdict(True, None, None, {"mode": "resting_below_market"})

    # Guard 4: Wide-Spread & Thin-Book Liquidity Guard
    if quote.best_ask > ZERO and quote.best_bid > ZERO:
        spread_pct = (quote.best_ask - quote.best_bid) / quote.best_ask
        if spread_pct > guards.max_entry_spread_pct:
            return SafeguardVerdict(
                False,
                "WIDE_SPREAD_BLOCK",
                None,
                {"spread_pct": str(spread_pct), "max_allowed": str(guards.max_entry_spread_pct)},
            )

    if book and book.asks and guards.min_top_book_depth_multiplier > ZERO:
        min_depth = Decimal(planned_contracts) * guards.min_top_book_depth_multiplier
        if book.top_ask_depth < min_depth:
            return SafeguardVerdict(
                False,
                "THIN_ORDERBOOK_DEPTH_BLOCK",
                None,
                {"top_ask_depth": str(book.top_ask_depth), "min_required": str(min_depth)},
            )

    # Guard 5: LTP vs Mark Price Divergence Guard
    if quote.mark_price > ZERO and quote.ltp > ZERO:
        divergence = abs(quote.ltp - quote.mark_price) / quote.mark_price
        if divergence > guards.max_ltp_mark_deviation_pct:
            return SafeguardVerdict(
                False,
                "LTP_MARK_DIVERGENCE_BLOCK",
                None,
                {"ltp": str(quote.ltp), "mark_price": str(quote.mark_price), "divergence": str(divergence)},
            )

    # Guard 6: Max open lots optional cap
    if cfg.max_open_lots is not None and len([l for l in open_lots if l.remaining_contracts > 0]) >= cfg.max_open_lots:
        return SafeguardVerdict(
            False,
            "MAX_OPEN_LOTS_REACHED",
            BotStatus.HOLDING_ACTIVE,
            {"max_open_lots": cfg.max_open_lots},
        )

    return SafeguardVerdict(True)
