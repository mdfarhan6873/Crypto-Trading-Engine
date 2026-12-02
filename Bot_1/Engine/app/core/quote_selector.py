"""Intelligent Bid/Ask & L2 OrderBook pricing engine."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.models.domain import L2OrderBook, MarketQuote
from app.utils.decimal_math import ZERO, ceil_to_tick, floor_to_tick


@dataclass(frozen=True)
class QuoteDecision:
    """Result of smart Bid/Ask evaluation."""

    limit_price: Decimal
    order_type: str
    post_only: bool
    reason: str
    price_improvement_usd: Decimal = ZERO


def select_buy_quote(
    target_buy_price: Decimal,
    quote: MarketQuote,
    book: L2OrderBook | None,
    tick_size: Decimal,
    mode: str = "SMART_BID_ASK_MAKER",
    max_spread_bps: Decimal = Decimal("5.0"),
) -> QuoteDecision:
    """
    Choose optimal buy limit price <= target_buy_price using live Best Bid / Best Ask.
    - If market sits well above target_buy_price: rest Maker limit cleanly at target_buy_price.
    - If market dips to/below target_buy_price: capture price improvement below target_buy_price
      while maintaining post_only Maker fees (or crossing BestAsk when spread is tiny in FAST mode).
    """
    best_bid = quote.best_bid
    best_ask = quote.best_ask
    if book and book.bids and book.asks:
        best_bid = max(best_bid, book.bids[0].price) if best_bid <= ZERO else book.bids[0].price
        best_ask = book.asks[0].price if book.asks[0].price > ZERO else best_ask

    target = floor_to_tick(target_buy_price, tick_size)
    if best_ask <= ZERO or best_bid <= ZERO:
        return QuoteDecision(target, "limit_order", True, "RESTING_TARGET_NO_QUOTES")

    spread = best_ask - best_bid
    spread_bps = (spread / best_ask) * Decimal("10000")

    # Case 1: Market sits strictly above buy target -> rest Maker limit at target
    if best_ask > target and best_bid > target:
        return QuoteDecision(target, "limit_order", True, "RESTING_DIP_MAKER")

    # Case 2: Market is at or below buy target (dip triggered!)
    if mode == "SMART_BID_ASK_FAST" and spread_bps <= max_spread_bps and best_ask <= target:
        improvement = max(ZERO, target - best_ask)
        return QuoteDecision(best_ask, "limit_order", False, "FAST_ASK_CROSS_BELOW_TARGET", improvement)

    # SMART_BID_ASK_MAKER: peg strictly below best_ask so post_only succeeds with price improvement
    if spread > tick_size:
        candidate = min(target, floor_to_tick(best_ask - tick_size, tick_size))
    else:
        candidate = min(target, floor_to_tick(best_bid, tick_size))

    candidate = max(tick_size, candidate)
    improvement = max(ZERO, target - candidate)
    return QuoteDecision(candidate, "limit_order", True, "SMART_MAKER_BID_IMPROVEMENT", improvement)


def select_sell_quote(
    target_sell_price: Decimal,
    quote: MarketQuote,
    book: L2OrderBook | None,
    tick_size: Decimal,
) -> QuoteDecision:
    """
    Choose optimal reduce_only sell price >= target_sell_price.
    Hard invariant: NEVER returns a price below target_sell_price!
    """
    best_bid = quote.best_bid
    best_ask = quote.best_ask
    if book and book.bids and book.asks:
        best_bid = book.bids[0].price if book.bids[0].price > ZERO else best_bid
        best_ask = book.asks[0].price if book.asks[0].price > ZERO else best_ask

    floor_target = ceil_to_tick(target_sell_price, tick_size)

    # If market Bid already meets or exceeds our profit target (e.g. startup gap-up or trailing callback):
    if best_bid >= floor_target:
        # Take BestBid directly (guaranteed >= floor_target) for immediate profitable capture
        improvement = best_bid - floor_target
        return QuoteDecision(
            floor_to_tick(best_bid, tick_size),
            "limit_order",
            False,
            "IMMEDIATE_BID_FILL_AT_OR_ABOVE_TP",
            improvement,
        )

    # Market is below target_sell_price -> rest reduce_only Maker limit cleanly at floor_target
    if best_ask > floor_target:
        candidate = max(floor_target, ceil_to_tick(best_ask - tick_size, tick_size))
        return QuoteDecision(candidate, "limit_order", True, "RESTING_TP_MAKER_ABOVE_ASK")

    return QuoteDecision(floor_target, "limit_order", True, "RESTING_TP_MAKER_AT_TARGET")
