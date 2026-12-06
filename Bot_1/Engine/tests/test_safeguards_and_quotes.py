"""Tests for all 7 execution safeguards and intelligent Bid/Ask quote selection."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.core.quote_selector import select_buy_quote, select_sell_quote
from app.core.safeguards import evaluate_buy_safeguards
from app.models.domain import (
    BotDocument,
    BotStatus,
    EnvironmentProfile,
    L2OrderBook,
    MarketQuote,
    OrderBookLevel,
    PositionLot,
    ProductSpec,
    SafeguardsConfig,
    StrategyConfig,
)
from app.utils.decimal_math import extract_fill_fee_gst_inr, extract_delta_book_levels, parse_delta_quote


def make_product() -> ProductSpec:
    return ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))


def make_bot() -> BotDocument:
    return BotDocument(
        bot_id="bot_guard01",
        name="Guard Bot",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("90000"),
        center_point_usd=Decimal("90000"),
        strategy_config=StrategyConfig(
            safeguards=SafeguardsConfig(
                min_seconds_between_buys=15,
                burst_max_buys=3,
                burst_window_sec=120,
                burst_cooldown_sec=300,
                max_entry_spread_pct=Decimal("0.0035"),
                max_ltp_mark_deviation_pct=Decimal("0.01"),
                max_funding_rate_8h_pause=Decimal("0.0008"),
            )
        ),
    )


def test_smart_bid_ask_quote_improvement_and_profit_floor():
    tick = Decimal("0.5")
    # Market dropped below buy target 89100 -> BestBid=89050, BestAsk=89060 -> peg maker at 89059.5!
    quote_dip = MarketQuote(
        symbol="BTCUSD", ltp=Decimal("89055"), mark_price=Decimal("89055"),
        best_bid=Decimal("89050"), best_ask=Decimal("89060"),
    )
    dec = select_buy_quote(Decimal("89100"), quote_dip, None, tick, mode="SMART_BID_ASK_MAKER")
    assert dec.post_only is True
    assert dec.limit_price == Decimal("89059.5")
    assert dec.price_improvement_usd == Decimal("40.5")

    # Sell quote NEVER prices below target_sell_price
    dec_sell_low = select_sell_quote(Decimal("90000"), quote_dip, None, tick)
    assert dec_sell_low.limit_price == Decimal("90000.0")

    # Gap-up above sell target -> takes BestBid >= target
    quote_gap = MarketQuote(
        symbol="BTCUSD", ltp=Decimal("91200"), mark_price=Decimal("91200"),
        best_bid=Decimal("91190"), best_ask=Decimal("91200"),
    )
    dec_sell_up = select_sell_quote(Decimal("90000"), quote_gap, None, tick)
    assert dec_sell_up.limit_price == Decimal("91190.0")


def test_all_safeguards_block_unsafe_conditions():
    prod = make_product()
    bot = make_bot()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    # 1. Wide spread block (>0.35%)
    q_wide = MarketQuote(symbol="BTCUSD", ltp=Decimal("89100"), mark_price=Decimal("89100"), best_bid=Decimal("88000"), best_ask=Decimal("89100"))
    v1 = evaluate_buy_safeguards(bot, Decimal("89100"), 10, [], q_wide, None, prod, now)
    assert not v1.allowed and v1.reason == "WIDE_SPREAD_BLOCK"

    # 2. LTP vs Mark divergence (>1%)
    q_div = MarketQuote(symbol="BTCUSD", ltp=Decimal("88000"), mark_price=Decimal("90000"), best_bid=Decimal("88000"), best_ask=Decimal("88010"))
    v2 = evaluate_buy_safeguards(bot, Decimal("89100"), 10, [], q_div, None, prod, now)
    assert not v2.allowed and v2.reason == "LTP_MARK_DIVERGENCE_BLOCK"

    # 3. High positive 8h funding (>0.08%) does NOT pause or block buys (funding freeze removed)
    q_fund = MarketQuote(symbol="BTCUSD", ltp=Decimal("89100"), mark_price=Decimal("89100"), best_bid=Decimal("89095"), best_ask=Decimal("89100"), funding_rate_8h=Decimal("0.0012"))
    v3 = evaluate_buy_safeguards(bot, Decimal("89100"), 10, [], q_fund, None, prod, now)
    assert v3.allowed is True and v3.override_status is None

    # 4. Thin orderbook block (< 2x lot_size)
    q_ok = MarketQuote(symbol="BTCUSD", ltp=Decimal("89100"), mark_price=Decimal("89100"), best_bid=Decimal("89095"), best_ask=Decimal("89100"))
    thin_book = L2OrderBook(symbol="BTCUSD", bids=[OrderBookLevel(price=Decimal("89095"), size=Decimal("5"))], asks=[OrderBookLevel(price=Decimal("89100"), size=Decimal("5"))])
    v4 = evaluate_buy_safeguards(bot, Decimal("89100"), 10, [], q_ok, thin_book, prod, now)
    assert not v4.allowed and v4.reason == "THIN_ORDERBOOK_DEPTH_BLOCK"

    # 5. Cooldown period removed -> rapid consecutive buys are allowed without COOLDOWN_VELOCITY block
    bot.last_buy_at = now - timedelta(seconds=1)
    bot.recent_buy_timestamps = [now - timedelta(seconds=5), now - timedelta(seconds=3), now - timedelta(seconds=1)]
    v5 = evaluate_buy_safeguards(bot, Decimal("89100"), 10, [], q_ok, None, prod, now)
    assert v5.allowed is True and v5.override_status is None


def test_delta_india_quote_orderbook_and_fee_normalization():
    # Delta REST/WS funding_rate is in percentage (0.004 = 0.004% -> 0.00004 ratio < 0.0008 freeze threshold)
    parsed = parse_delta_quote(
        {
            "symbol": "BTCUSD",
            "close": "58250.5",
            "mark_price": "58250.2",
            "funding_rate": "0.004",
            "quotes": {"best_bid": "58250", "best_ask": "58250.5"},
        }
    )
    assert parsed["funding_rate_8h"] == Decimal("0.00004")

    # WS l2_orderbook uses "limit_price", REST uses "price"
    ws_levels = extract_delta_book_levels([{"limit_price": "58272.0", "size": 6866}])
    rest_levels = extract_delta_book_levels([{"price": "58250.0", "size": 2177}])
    assert ws_levels == [(Decimal("58272.0"), Decimal("6866"))]
    assert rest_levels == [(Decimal("58250.0"), Decimal("2177"))]

    # Delta commission already includes 18% GST in settling asset USD
    fee_inr, gst_inr = extract_fill_fee_gst_inr(
        {"commission": "0.01281126", "settling_asset_symbol": "USD"},
        inr_rate=Decimal("85"),
        gst_rate=Decimal("0.18"),
    )
    assert fee_inr + gst_inr == Decimal("1.09")
    assert gst_inr > Decimal("0")
