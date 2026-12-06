"""State-machine tests for Dynamic Center Point, Startup Catch-Up, Upper Buy Limit & Exhaustion."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.core.center_engine import (
    adopt_exchange_surplus_lots,
    apply_buy_fill,
    apply_recorded_grid_sell_fill,
    apply_sell_fill,
    apply_startup_catchup,
    build_desired_buy_slots,
    build_desired_sell_slots,
    compute_next_buy_price,
    compute_next_sell_price,
    evaluate_tick_actions,
)
from app.models.domain import (
    BotDocument,
    BotStatus,
    EnvironmentProfile,
    MarketQuote,
    PositionLot,
    ProductSpec,
    SafeguardsConfig,
    StrategyConfig,
)


def make_btc_product() -> ProductSpec:
    return ProductSpec(
        product_id=27,
        symbol="BTCUSD",
        tick_size=Decimal("0.01"),
        contract_value=Decimal("1"),
    )


def make_bot(start_price: Decimal = Decimal("100.00"), **kwargs) -> BotDocument:
    cfg = kwargs.pop(
        "strategy_config",
        StrategyConfig(
            buy_dip_pct=Decimal("0.01"),
            sell_profit_pct=Decimal("0.01"),
            tp_mode="STRICT_GROSS_PCT",
            min_open_gap_pct=Decimal("0.0"),
            order_size_value=Decimal("10"),
            leverage=1,
            safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
        ),
    )
    return BotDocument(
        bot_id="bot_test01",
        name="Test Dynamic Center Bot",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=start_price,
        center_point_usd=start_price,
        strategy_config=cfg,
        **kwargs,
    )


def test_dynamic_center_oscillation_exact_flow():
    """Verify Image 3 flow: 100 -> buy 99 -> buy 98.01 -> buy 97.03 -> sell 98.00 updates NextBuy=97.02."""
    product = make_btc_product()
    bot = make_bot(Decimal("100.00"))
    open_lots: list[PositionLot] = []
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    assert compute_next_buy_price(bot, open_lots, product.tick_size) == Decimal("99.00")

    # Step 1: Dip 1% -> Buy 10 @ 99.00
    q99 = MarketQuote(symbol="BTCUSD", ltp=Decimal("99.00"), mark_price=Decimal("99.00"), best_bid=Decimal("98.99"), best_ask=Decimal("99.00"))
    lot1, _ = apply_buy_fill(bot, open_lots, Decimal("99.00"), 10, Decimal("0"), Decimal("0"), product, q99, None, "b1", now)
    assert bot.center_point_usd == Decimal("99.00")
    assert bot.next_buy_price_usd == Decimal("98.01")
    assert lot1.target_sell_price_usd == Decimal("99.99")

    # Step 2: Dip 1% -> Buy 10 @ 98.01
    lot2, _ = apply_buy_fill(bot, open_lots, Decimal("98.01"), 10, Decimal("0"), Decimal("0"), product, q99, None, "b2", now + timedelta(minutes=1))
    assert bot.center_point_usd == Decimal("98.01")
    assert bot.next_buy_price_usd == Decimal("97.02")  # floor(98.01 * 0.99 = 97.0299) -> 97.02
    assert lot2.target_sell_price_usd == Decimal("99.00")

    # Step 3: Buy 10 @ 97.03
    lot3, _ = apply_buy_fill(bot, open_lots, Decimal("97.03"), 10, Decimal("0"), Decimal("0"), product, q99, None, "b3", now + timedelta(minutes=2))
    assert bot.exchange_net_position.net_contracts == 30
    assert lot3.target_sell_price_usd == Decimal("98.01")

    # Step 4: Sell Lot #3 @ 98.00 -> Center=98.00, NextBuy=97.02, NetContracts=20
    apply_sell_fill(bot, open_lots, lot3, Decimal("98.00"), 10, Decimal("0"), Decimal("0"), product, now + timedelta(minutes=3))
    assert bot.center_point_usd == Decimal("98.00")
    assert bot.next_buy_price_usd == Decimal("97.02")
    assert bot.exchange_net_position.net_contracts == 20

    # Unwind remaining lots until 0 holdings
    apply_sell_fill(bot, open_lots, lot2, Decimal("99.00"), 10, Decimal("0"), Decimal("0"), product, now + timedelta(minutes=4))
    apply_sell_fill(bot, open_lots, lot1, Decimal("99.99"), 10, Decimal("0"), Decimal("0"), product, now + timedelta(minutes=5))
    assert bot.exchange_net_position.net_contracts == 0
    assert bot.status == BotStatus.ARMED_FLAT


def test_startup_catchup_sells_overdue_lots_and_promotes_center():
    """When system turns back ON at 110 above stale Center=100, overdue lots sell and Center updates to 110."""
    product = make_btc_product()
    bot = make_bot(Decimal("100.00"))
    open_lots: list[PositionLot] = []
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    q_entry = MarketQuote(symbol="BTCUSD", ltp=Decimal("99.00"), mark_price=Decimal("99.00"), best_bid=Decimal("98.99"), best_ask=Decimal("99.00"))
    lot1, _ = apply_buy_fill(bot, open_lots, Decimal("99.00"), 10, Decimal("0"), Decimal("0"), product, q_entry, None, "b1", now)

    # System restarts when LTP jumped to 110.00
    q_up = MarketQuote(symbol="BTCUSD", ltp=Decimal("110.00"), mark_price=Decimal("110.00"), best_bid=Decimal("109.99"), best_ask=Decimal("110.01"))
    sell_actions, catchup_evt = apply_startup_catchup(bot, open_lots, q_up, None, product, now + timedelta(hours=2))

    assert len(sell_actions) == 1
    assert sell_actions[0].lot_id == lot1.lot_id
    assert sell_actions[0].decision.limit_price >= lot1.target_sell_price_usd
    assert catchup_evt is not None
    assert bot.center_point_usd == Decimal("110.00")
    assert bot.next_buy_price_usd == Decimal("108.90")


def test_upper_buy_limit_blocks_new_buys_but_keeps_sells_active():
    """Above max_buy_price_usd, bot enters UPPER_LIMIT_SELL_ONLY (0 new buys) while trailing/selling open lots."""
    product = make_btc_product()
    bot = make_bot(Decimal("100.00"), max_buy_price_usd=Decimal("105.00"))
    bot.active_buy_client_oid = "b1_active"
    open_lots: list[PositionLot] = []
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    q_above = MarketQuote(symbol="BTCUSD", ltp=Decimal("108.00"), mark_price=Decimal("108.00"), best_bid=Decimal("107.99"), best_ask=Decimal("108.01"))
    plan = evaluate_tick_actions(bot, open_lots, q_above, None, product, Decimal("500000"), now)

    assert plan.new_status == BotStatus.UPPER_LIMIT_SELL_ONLY
    assert plan.cancel_active_buy is True
    assert plan.buy_intent is None


def test_funds_exhausted_transitions_cleanly_and_resumes_on_profit_sell():
    """Bot enters FUNDS_EXHAUSTED_HOLDING when wallet INR < 1 lot, then resumes after profitable sell."""
    product = make_btc_product()
    bot = make_bot(Decimal("100.00"))
    open_lots: list[PositionLot] = []
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    q_low = MarketQuote(symbol="BTCUSD", ltp=Decimal("99.50"), mark_price=Decimal("99.50"), best_bid=Decimal("99.49"), best_ask=Decimal("99.51"))
    lot1, _ = apply_buy_fill(bot, open_lots, Decimal("99.00"), 10, Decimal("0"), Decimal("0"), product, q_low, None, "b1", now)

    # Wallet only has 50 INR left (< ~84k needed for 10 contracts * $98 * 85 INR)
    plan = evaluate_tick_actions(bot, open_lots, q_low, None, product, Decimal("50"), now + timedelta(minutes=1))
    assert plan.funds_exhausted is True
    assert plan.new_status == BotStatus.FUNDS_EXHAUSTED_HOLDING
    assert plan.buy_intent is None

    bot.status = BotStatus.FUNDS_EXHAUSTED_HOLDING
    apply_sell_fill(bot, open_lots, lot1, Decimal("99.99"), 10, Decimal("0"), Decimal("0"), product, now + timedelta(minutes=2))
    assert bot.status == BotStatus.ARMED_FLAT


def test_trailing_tp_never_closes_below_profit_floor():
    """TRAILING_TP_FLOOR tracks peaks above target_sell_price and exits on callback strictly >= target_sell_price."""
    product = make_btc_product()
    cfg = StrategyConfig(
        strategy_mode="PROFIT_FLOOR_LOTS",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        exit_mode="TRAILING_TP_FLOOR",
        trailing_tp_callback_pct=Decimal("0.005"),
        min_open_gap_pct=Decimal("0.0"),
        order_size_value=Decimal("10"),
        leverage=1,
        safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
    )
    bot = make_bot(Decimal("100.00"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    q_buy = MarketQuote(symbol="BTCUSD", ltp=Decimal("99.00"), mark_price=Decimal("99.00"), best_bid=Decimal("98.99"), best_ask=Decimal("99.00"))
    lot1, _ = apply_buy_fill(bot, open_lots, Decimal("99.00"), 10, Decimal("0"), Decimal("0"), product, q_buy, None, "b1", now)
    assert lot1.target_sell_price_usd == Decimal("99.99")

    # Surge to 104.00 -> sets trailing_peak_usd = 104.00 without selling yet
    q_peak = MarketQuote(symbol="BTCUSD", ltp=Decimal("104.00"), mark_price=Decimal("104.00"), best_bid=Decimal("104.00"), best_ask=Decimal("104.01"))
    plan1 = evaluate_tick_actions(bot, open_lots, q_peak, None, product, Decimal("500000"), now + timedelta(minutes=1))
    assert plan1.trailing_peak_updates[lot1.lot_id] == Decimal("104.00")
    assert len(plan1.sell_actions) == 0

    lot1.trailing_peak_usd = Decimal("104.00")
    # Pull back 0.6% -> triggers trailing sell at 103.38 (way above 99.99!)
    q_pullback = MarketQuote(symbol="BTCUSD", ltp=Decimal("103.38"), mark_price=Decimal("103.38"), best_bid=Decimal("103.38"), best_ask=Decimal("103.39"))
    plan2 = evaluate_tick_actions(bot, open_lots, q_pullback, None, product, Decimal("500000"), now + timedelta(minutes=2))
    assert len(plan2.sell_actions) == 1
    assert plan2.sell_actions[0].decision.limit_price == Decimal("103.38")
    assert plan2.sell_actions[0].decision.limit_price >= lot1.target_sell_price_usd


def test_adopt_20_existing_lots_sell_on_every_up_and_buy_on_dip():
    """PROFIT_FLOOR_LOTS adopts 20 lots with laddered cost-basis targets above entry."""
    product = ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))
    cfg = StrategyConfig(
        strategy_mode="PROFIT_FLOOR_LOTS",
        buy_dip_pct=Decimal("0.005"),
        sell_profit_pct=Decimal("0.005"),
        order_size_value=Decimal("1"),
        leverage=1,
        allow_buy_above_lowest_open=True,
    )
    bot = make_bot(Decimal("58000"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("58000"), mark_price=Decimal("58000"), best_bid=Decimal("57999.5"), best_ask=Decimal("58000"))

    # Exchange already holds 20 long contracts @ $57,000 before starting bot
    adopted, ep = adopt_exchange_surplus_lots(
        bot=bot,
        open_lots=open_lots,
        surplus_contracts=20,
        exchange_entry_price_usd=Decimal("57000"),
        quote=q0,
        product=product,
        now=now,
    )
    assert len(adopted) == 20
    assert ep is not None and ep.action == "ADOPTED_HOLDINGS"
    assert bot.exchange_net_position.net_contracts == 20
    assert bot.status == BotStatus.HOLDING_ACTIVE

    # Targets strictly climb on every +0.5% up and start strictly above live price so not dumped at once
    targets = [l.target_sell_price_usd for l in adopted]
    assert targets[0] > Decimal("58000")
    assert all(targets[i] > targets[i - 1] for i in range(1, len(targets)))

    # When price rises past Lot 1 target, only Lot 1 sells (decreasing holding 20 -> 19)
    q_up = MarketQuote(symbol="BTCUSD", ltp=targets[0], mark_price=targets[0], best_bid=targets[0], best_ask=targets[0] + Decimal("0.5"))
    plan_up = evaluate_tick_actions(bot, open_lots, q_up, None, product, Decimal("250000"), now + timedelta(minutes=1))
    # All 20 lots in FIXED_LIMIT_BOOK place resting sells (within price band) and next_buy remains active at -0.5%
    assert bot.next_buy_price_usd is not None and bot.next_buy_price_usd < bot.center_point_usd

    # Selling Lot #1 reduces holdings 20 -> 19 and raises C -> next_buy updates cleanly above entry ($57,000)
    apply_sell_fill(bot, open_lots, adopted[0], targets[0], 1, Decimal("1.17"), Decimal("0.21"), product, now + timedelta(minutes=2))
    assert bot.exchange_net_position.net_contracts == 19
    assert bot.center_point_usd == targets[0]
    assert bot.next_buy_price_usd == Decimal("57998.5")

    # Selling Lot #2 further raises C & next_buy well above starting $58,000 despite 18 lots held below
    apply_sell_fill(bot, open_lots, adopted[1], targets[1], 1, Decimal("1.17"), Decimal("0.21"), product, now + timedelta(minutes=3))
    assert bot.exchange_net_position.net_contracts == 18
    assert bot.center_point_usd == targets[1]
    assert bot.next_buy_price_usd > Decimal("58200")


def test_recorded_point_grid_sells_on_jump_buys_on_dip_updating_center():
    """Pure Recorded-Point Grid sells on every jump from C even with higher underwater entry, and buys on every dip."""
    product = ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.005"),
        sell_profit_pct=Decimal("0.005"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
    )
    bot = make_bot(Decimal("58000"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("58000"), mark_price=Decimal("58000"), best_bid=Decimal("57999.5"), best_ask=Decimal("58000"))

    # Adopt 9 existing contracts bought previously at $69,957
    adopted, _ = adopt_exchange_surplus_lots(
        bot=bot,
        open_lots=open_lots,
        surplus_contracts=9,
        exchange_entry_price_usd=Decimal("69957"),
        quote=q0,
        product=product,
        now=now,
    )
    assert len(adopted) == 9
    assert bot.next_sell_price_usd == Decimal("58290.0")  # +0.5% above C=58000
    assert bot.next_buy_price_usd == Decimal("57710.0")   # -0.5% below C=58000

    # Price jumps +0.5% from C=58000 to 58290 -> grid_sell_intent triggers even though entry was $69,957!
    q_jump = MarketQuote(symbol="BTCUSD", ltp=Decimal("58290"), mark_price=Decimal("58290"), best_bid=Decimal("58290"), best_ask=Decimal("58290.5"))
    plan_jump = evaluate_tick_actions(bot, open_lots, q_jump, None, product, Decimal("100000"), now + timedelta(minutes=1))
    assert plan_jump.grid_sell_intent is not None
    assert plan_jump.grid_sell_intent.contracts == 1
    assert plan_jump.grid_sell_intent.decision.limit_price == Decimal("58290.0")

    # Apply sell -> holdings 9 -> 8, C becomes 58290, B1 placed at prev_C (58000), S1 shifts up to 58581.5
    mod_lots, ep_sell = apply_recorded_grid_sell_fill(
        bot, open_lots, Decimal("58290"), 1, Decimal("1.0"), Decimal("0.18"), product, now + timedelta(minutes=1)
    )
    assert len(mod_lots) == 1
    assert bot.exchange_net_position.net_contracts == 8
    assert bot.center_point_usd == Decimal("58290")
    assert bot.next_buy_price_usd == Decimal("58000")
    assert compute_next_sell_price(bot, open_lots, product) == Decimal("58581.5")

    # Price dips back to prev_C (58000) -> buys 1 adding 8 -> 9, C becomes 58000, S1 resets to prev_C (58290), B1 becomes 57710.0
    lot_dip, ep_buy = apply_buy_fill(
        bot, open_lots, Decimal("58000"), 1, Decimal("1.0"), Decimal("0.18"), product, q0, None, "b_dip", now + timedelta(minutes=2)
    )
    assert bot.exchange_net_position.net_contracts == 9
    assert bot.center_point_usd == Decimal("58000")
    assert bot.next_sell_price_usd == Decimal("58290")
    assert bot.next_buy_price_usd == Decimal("57710.0")

    # Subsequent jump to 58290 closes lowest-entry dip lot first (net profit!) leaving original adopted 8 untouched
    mod2, ep_rejump = apply_recorded_grid_sell_fill(
        bot, open_lots, Decimal("58290"), 1, Decimal("1.0"), Decimal("0.18"), product, now + timedelta(minutes=3)
    )
    assert mod2[0].lot_id == lot_dip.lot_id
    assert ep_rejump.net_pnl_inr > Decimal("0")
    assert bot.exchange_net_position.net_contracts == 8


def test_sliding_window_caps_sells_by_holdings_and_buys_by_free_funds():
    """Only 2 held batches -> max 2 Sell rungs; wallet only covers 2 batches -> max 2 Buy rungs."""
    product = make_btc_product()
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
        funding_cushion_pct=Decimal("0"),
    )
    bot = make_bot(Decimal("100.00"), strategy_config=cfg)
    # usd_inr_rate=85 -> 1 contract @ $100 = Rs 8,500 margin. Wallet Rs 18,000 affords only 2 buys (99, 98.01), NOT 3.
    sell_slots = build_desired_sell_slots(bot, sellable_contracts=2, product=product, preserve_existing=False)
    buy_slots = build_desired_buy_slots(bot, [], Decimal("18000"), product, preserve_existing=False)

    assert [s.target_price_usd for s in sell_slots] == [Decimal("101.00"), Decimal("102.01")]
    assert [b.target_price_usd for b in buy_slots] == [Decimal("99.00"), Decimal("98.01")]


def test_sliding_window_buy_fill_removes_top_s5_and_adds_sell_at_prev_center():
    """Executing B1 shifts C=B1, removes topmost S5, and prepends S1 at prev_C (keeping max 5 sells)."""
    product = make_btc_product()
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("100.00"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("100"), mark_price=Decimal("100"), best_bid=Decimal("99.99"), best_ask=Decimal("100.00"))
    adopt_exchange_surplus_lots(bot, open_lots, 6, Decimal("100"), q0, product, now)

    bot.active_sell_orders = build_desired_sell_slots(bot, 6, product, preserve_existing=False)
    bot.active_buy_orders = build_desired_buy_slots(bot, open_lots, Decimal("100000"), product, preserve_existing=False)
    assert [s.target_price_usd for s in bot.active_sell_orders] == [
        Decimal("101.00"),
        Decimal("102.01"),
        Decimal("103.04"),
        Decimal("104.08"),
        Decimal("105.13"),
    ]
    assert [b.target_price_usd for b in bot.active_buy_orders] == [
        Decimal("99.00"),
        Decimal("98.01"),
        Decimal("97.02"),
        Decimal("96.04"),
        Decimal("95.07"),
    ]

    # B1 @ 99.00 executes -> C becomes 99.00, S5 (105.13) dropped, S1 added at prev_C (100.00)
    apply_buy_fill(bot, open_lots, Decimal("99.00"), 1, Decimal("0.5"), Decimal("0.09"), product, q0, None, "b_w1", now + timedelta(minutes=1))
    assert bot.center_point_usd == Decimal("99.00")
    sell_prices = [s.target_price_usd for s in bot.active_sell_orders]
    assert len(sell_prices) == 5
    assert Decimal("105.13") not in sell_prices
    assert sell_prices == [Decimal("100.00"), Decimal("101.00"), Decimal("102.01"), Decimal("103.04"), Decimal("104.08")]
    assert bot.next_sell_price_usd == Decimal("100.00")


def test_sliding_window_sell_fill_removes_bottom_b5_and_adds_buy_at_prev_center():
    """Executing S1 shifts C=S1, removes bottommost B5, prepends B1 at prev_C, and keeps up to 5 sells."""
    product = make_btc_product()
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("100.00"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("100"), mark_price=Decimal("100"), best_bid=Decimal("99.99"), best_ask=Decimal("100.00"))
    adopt_exchange_surplus_lots(bot, open_lots, 7, Decimal("100"), q0, product, now)

    bot.active_sell_orders = build_desired_sell_slots(bot, 7, product, preserve_existing=False)
    bot.active_buy_orders = build_desired_buy_slots(bot, open_lots, Decimal("100000"), product, preserve_existing=False)

    # S1 @ 101.00 executes -> C becomes 101.00, B5 (95.07) removed, B1 placed at prev_C (100.00), S5 replenished
    apply_recorded_grid_sell_fill(bot, open_lots, Decimal("101.00"), 1, Decimal("0.5"), Decimal("0.09"), product, now + timedelta(minutes=1))
    assert bot.center_point_usd == Decimal("101.00")
    buy_prices = [b.target_price_usd for b in bot.active_buy_orders]
    assert len(buy_prices) == 5
    assert Decimal("95.07") not in buy_prices
    assert buy_prices[0] == Decimal("100.00")
    assert bot.next_buy_price_usd == Decimal("100.00")
    assert len(bot.active_sell_orders) == 5
    assert bot.active_sell_orders[0].target_price_usd == Decimal("102.01")


def test_trailing_tp_floor_double_jump_ratchet_triggers_sell_at_2x():
    """In Trailing TP Surge mode with >1 held batch, surging to 2x target immediately triggers S1 instead of waiting for callback."""
    product = make_btc_product()
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        exit_mode="TRAILING_TP_FLOOR",
        trailing_tp_callback_pct=Decimal("0.005"),
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("100.00"), strategy_config=cfg)
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("100"), mark_price=Decimal("100"), best_bid=Decimal("100"), best_ask=Decimal("100.01"))
    adopt_exchange_surplus_lots(bot, open_lots, 2, Decimal("100"), q0, product, now)

    # First jump past S1 (101.00) -> trails peak without selling immediately
    q1 = MarketQuote(symbol="BTCUSD", ltp=Decimal("101.20"), mark_price=Decimal("101.20"), best_bid=Decimal("101.20"), best_ask=Decimal("101.21"))
    p1 = evaluate_tick_actions(bot, open_lots, q1, None, product, Decimal("100000"), now + timedelta(seconds=10))
    assert p1.grid_sell_intent is None
    assert p1.grid_trailing_peak_update == Decimal("101.20")

    # Price surges straight to 2x tier (102.05 >= 102.01) -> ratchets S1 immediately while holding 2nd batch
    q2 = MarketQuote(symbol="BTCUSD", ltp=Decimal("102.05"), mark_price=Decimal("102.05"), best_bid=Decimal("102.05"), best_ask=Decimal("102.06"))
    p2 = evaluate_tick_actions(bot, open_lots, q2, None, product, Decimal("100000"), now + timedelta(seconds=20))
    assert p2.grid_sell_intent is not None
    assert p2.grid_sell_intent.contracts == 1
    assert p2.grid_sell_intent.decision.limit_price == Decimal("102.05")


def test_eth_uniform_015_sell_rungs_and_spike_self_alignment():
    """Verify exact 0.15% ETH sell steps (no 5x fee stacking) and auto-healing of compressed spike rungs [1719.35, 1720.95, 1723.95]."""
    from app.models.domain import GridOrderSlot, OrderSide

    eth = ProductSpec(product_id=3136, symbol="ETHUSD", tick_size=Decimal("0.05"), contract_value=Decimal("0.01"))
    cfg_exact = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.0015"),
        sell_profit_pct=Decimal("0.0015"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("1714.95"), strategy_config=cfg_exact)
    bot.symbol = "ETHUSD"
    bot.product_id = 3136

    # Exact symmetric 0.15% rungs around C=$1,714.95 (+$2.60 step matching -$2.60 buys)
    sells = build_desired_sell_slots(bot, 3, eth, preserve_existing=False)
    assert [s.target_price_usd for s in sells] == [Decimal("1717.55"), Decimal("1720.15"), Decimal("1722.75")]

    # Even if tp_mode is NET_AFTER_FEES_GST_FUNDING, S2..S3 step by 0.15% (~$2.60) instead of stacking exit fee 3x
    bot.strategy_config.tp_mode = "NET_AFTER_FEES_GST_FUNDING"
    net_sells = build_desired_sell_slots(bot, 3, eth, preserve_existing=False)
    assert net_sells[0].target_price_usd == Decimal("1717.95")
    assert net_sells[1].target_price_usd == Decimal("1720.55")
    assert net_sells[2].target_price_usd == Decimal("1723.15")

    # Pure preservation rule: even after a deeper price-improved buy fill (-0.25%), keep ALL middle S1..S4 untouched, prepend prev_C, trim only S5
    bot.strategy_config.tp_mode = "STRICT_GROSS_PCT"
    bot.active_sell_orders = build_desired_sell_slots(bot, 6, eth, preserve_existing=False)
    assert len(bot.active_sell_orders) == 5
    orig_top_s5 = bot.active_sell_orders[4].target_price_usd
    orig_middle = [s.target_price_usd for s in bot.active_sell_orders[:4]]
    open_lots: list[PositionLot] = []
    now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    q0 = MarketQuote(symbol="ETHUSD", ltp=Decimal("1714.95"), mark_price=Decimal("1714.95"), best_bid=Decimal("1714.90"), best_ask=Decimal("1714.95"))
    adopt_exchange_surplus_lots(bot, open_lots, 6, Decimal("1714.95"), q0, eth, now)
    bot.active_sell_orders = build_desired_sell_slots(bot, 6, eth, preserve_existing=False)

    apply_buy_fill(bot, open_lots, Decimal("1710.65"), 1, Decimal("0.30"), Decimal("0.05"), eth, q0, "b_imp", "c_imp", now)
    kept_prices = [s.target_price_usd for s in bot.active_sell_orders]
    assert len(kept_prices) == 5
    assert kept_prices[0] == Decimal("1714.95")
    assert kept_prices[1:] == orig_middle
    assert orig_top_s5 not in kept_prices


def test_buy_collision_050x_dedupe_prevents_tight_overlap():
    """Verify colliding buy orders closer than 0.50x step (e.g. $1,686.75 vs $1,686.20, $0.55 apart) collapse cleanly while normal steps stay untouched."""
    from app.models.domain import GridOrderSlot, OrderSide

    eth = ProductSpec(product_id=3136, symbol="ETHUSD", tick_size=Decimal("0.05"), contract_value=Decimal("0.01"))
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.0015"),
        sell_profit_pct=Decimal("0.0015"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("1697.65"), strategy_config=cfg)
    bot.symbol = "ETHUSD"
    bot.product_id = 3136
    bot.active_buy_orders = [
        GridOrderSlot(rung_index=1, side=OrderSide.BUY, target_price_usd=Decimal("1695.10"), size=1, state="open"),
        GridOrderSlot(rung_index=2, side=OrderSide.BUY, target_price_usd=Decimal("1691.85"), size=1, state="open"),
        GridOrderSlot(rung_index=3, side=OrderSide.BUY, target_price_usd=Decimal("1689.70"), size=1, state="open"),
        GridOrderSlot(rung_index=4, side=OrderSide.BUY, target_price_usd=Decimal("1686.75"), size=1, state="open"),
        GridOrderSlot(rung_index=5, side=OrderSide.BUY, target_price_usd=Decimal("1686.20"), size=1, state="open"),
    ]
    buys = build_desired_buy_slots(bot, [], Decimal("100000"), eth, preserve_existing=True)
    prices = [b.target_price_usd for b in buys]
    assert len(prices) == 5
    # Normal B1..B4 kept untouched; colliding $1,686.20 ($0.55 below B4) replaced cleanly at -0.15% below $1,686.75
    assert prices[:4] == [Decimal("1695.10"), Decimal("1691.85"), Decimal("1689.70"), Decimal("1686.75")]
    assert prices[4] == Decimal("1684.20")


def test_flat_rally_follow_preserves_buys_and_spread_never_cancels_buys():
    """
    One-direction up while flat (`net_contracts == 0`):
    1) Small tick below +Jump% must NOT promote C or cancel resting Buys.
    2) Jumping >= +Jump% advances C +1x, prepends B1 @ prev_C, keeps middle Buys untouched, trims only bottommost B5.
    3) Wide spread / LTP-Mark divergence must NOT cancel already-resting Buy orders (`cancel_active_buy == False`).
    """
    from app.core.center_engine import shift_window_on_flat_rally_step

    eth = ProductSpec(product_id=3136, symbol="ETHUSD", tick_size=Decimal("0.05"), contract_value=Decimal("0.01"))
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
        rally_trail_when_flat=True,
    )
    bot = make_bot(Decimal("1700.00"), strategy_config=cfg)
    bot.symbol = "ETHUSD"
    bot.product_id = 3136
    bot.active_buy_orders = build_desired_buy_slots(bot, [], Decimal("100000"), eth, preserve_existing=False)
    orig_buys = [b.target_price_usd for b in bot.active_buy_orders]
    now = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)

    # 1. Small +0.2% tick below +1% jump target -> NO promotion
    q_small = MarketQuote(symbol="ETHUSD", ltp=Decimal("1703.40"), mark_price=Decimal("1703.40"), best_bid=Decimal("1703.35"), best_ask=Decimal("1703.40"))
    plan_small = evaluate_tick_actions(bot, [], q_small, None, eth, Decimal("100000"), now)
    assert plan_small.promote_center_to is None

    # 2. Full +1% jump to 1717.00 -> promotes C to 1717.00, keeps B1..B4 untouched, trims bottom B5
    q_jump = MarketQuote(symbol="ETHUSD", ltp=Decimal("1717.00"), mark_price=Decimal("1717.00"), best_bid=Decimal("1716.95"), best_ask=Decimal("1717.00"))
    plan_jump = evaluate_tick_actions(bot, [], q_jump, None, eth, Decimal("100000"), now + timedelta(seconds=10))
    assert plan_jump.promote_center_to == Decimal("1717.00")
    prev_c = bot.center_point_usd
    bot.center_point_usd = plan_jump.promote_center_to
    shift_window_on_flat_rally_step(bot, prev_c, bot.center_point_usd, [], eth)
    new_buys = [b.target_price_usd for b in bot.active_buy_orders]
    assert len(new_buys) == 5
    assert new_buys[0] == Decimal("1700.00")
    assert new_buys[1:] == orig_buys[:4]
    assert orig_buys[4] not in new_buys

    # 3. Sudden wide spread flicker -> resting Buy orders MUST NOT be cancelled!
    q_wide = MarketQuote(symbol="ETHUSD", ltp=Decimal("1717.00"), mark_price=Decimal("1717.00"), best_bid=Decimal("1700.00"), best_ask=Decimal("1730.00"))
    plan_wide = evaluate_tick_actions(bot, [], q_wide, None, eth, Decimal("100000"), now + timedelta(seconds=20))
    assert plan_wide.cancel_active_buy is False


def test_asymmetric_dip_jump_and_gap_fill_no_clustering():
    from app.models.domain import GridOrderSlot, OrderSide
    from app.utils.decimal_math import floor_to_tick

    eth = ProductSpec(
        product_id=3136,
        symbol="ETHUSD",
        tick_size=Decimal("0.05"),
        contract_value=Decimal("0.01"),
        maker_commission_rate=Decimal("0.0002"),
        taker_commission_rate=Decimal("0.0005"),
    )
    # Asymmetric config: tight Dip (0.20%) vs wide Jump (1.00%)
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        exit_mode="FIXED_LIMIT_BOOK",
        buy_dip_pct=Decimal("0.002"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="STRICT_GROSS_PCT",
        min_open_gap_pct=Decimal("0.0"),
        order_size_mode="CONTRACTS",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=5,
        safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
    )
    bot = make_bot(Decimal("1700.00"), strategy_config=cfg)
    bot.symbol = "ETHUSD"
    bot.product_id = 3136
    lots: list[PositionLot] = []
    now = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
    bot.active_buy_orders = build_desired_buy_slots(bot, lots, Decimal("100000"), eth, preserve_existing=False)
    b1_px = bot.active_buy_orders[0].target_price_usd
    b2_px = bot.active_buy_orders[1].target_price_usd
    assert b1_px == Decimal("1696.60")
    assert b2_px == Decimal("1693.20")

    # Consecutive Dip fills B1 -> B2 must preserve prev_C sells at 1700.00 and 1696.60
    q1 = MarketQuote(symbol="ETHUSD", ltp=b1_px, mark_price=b1_px, best_bid=b1_px, best_ask=b1_px)
    apply_buy_fill(bot, lots, b1_px, 1, Decimal("0"), Decimal("0"), eth, q1, None, "coid_b1", now)
    q2 = MarketQuote(symbol="ETHUSD", ltp=b2_px, mark_price=b2_px, best_bid=b2_px, best_ask=b2_px)
    apply_buy_fill(bot, lots, b2_px, 1, Decimal("0"), Decimal("0"), eth, q2, None, "coid_b2", now + timedelta(seconds=5))
    sell_prices = [s.target_price_usd for s in bot.active_sell_orders]
    assert sell_prices == [Decimal("1696.60"), Decimal("1700.00")]

    # Anti-clustering: inject a stale buy slot only $0.50 below C=1693.20 (< 0.50 * 0.2% ~= $1.65)
    bot.active_buy_orders.insert(
        0,
        GridOrderSlot(rung_index=1, side=OrderSide.BUY, target_price_usd=Decimal("1692.70"), size=1),
    )
    rebuilt_buys = build_desired_buy_slots(bot, lots, Decimal("100000"), eth, preserve_existing=True)
    assert Decimal("1692.70") not in [b.target_price_usd for b in rebuilt_buys]
    assert rebuilt_buys[0].target_price_usd == floor_to_tick(Decimal("1693.20") * Decimal("0.998"), Decimal("0.05"))

    # Surplus adoption in RECORDED_POINT_GRID with empty open_lots anchors from C (1700 -> 1717)
    bot2 = make_bot(Decimal("1700.00"), strategy_config=cfg)
    bot2.symbol = "ETHUSD"
    bot2.product_id = 3136
    lots2: list[PositionLot] = []
    q_eth = MarketQuote(symbol="ETHUSD", ltp=Decimal("1699.00"), mark_price=Decimal("1699.00"), best_bid=Decimal("1698.95"), best_ask=Decimal("1699.00"))
    adopted, _ = adopt_exchange_surplus_lots(bot2, lots2, 2, Decimal("1650.00"), q_eth, eth, now)
    assert len(adopted) == 2
    assert adopted[0].target_sell_price_usd == Decimal("1717.00")
    assert adopted[1].target_sell_price_usd == Decimal("1734.20")
    assert bot2.active_sell_orders[0].target_price_usd == Decimal("1717.00")


def test_exact_eth_and_btc_dip_jump_tick_calculations_and_fee_buffer():
    from app.utils.decimal_math import calc_lot_net_pnl_inr, ceil_to_tick, floor_to_tick

    eth = ProductSpec(
        product_id=3136,
        symbol="ETHUSD",
        tick_size=Decimal("0.05"),
        contract_value=Decimal("0.01"),
        maker_commission_rate=Decimal("0.0002"),
        taker_commission_rate=Decimal("0.0005"),
    )
    btc = ProductSpec(
        product_id=27,
        symbol="BTCUSD",
        tick_size=Decimal("0.5"),
        contract_value=Decimal("0.001"),
        maker_commission_rate=Decimal("0.0002"),
        taker_commission_rate=Decimal("0.0005"),
    )

    # 1. Exact ETH 0.15% Dip / 0.15% Jump
    cfg_exact = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        exit_mode="FIXED_LIMIT_BOOK",
        buy_dip_pct=Decimal("0.0015"),
        sell_profit_pct=Decimal("0.0015"),
        tp_mode="STRICT_GROSS_PCT",
        min_open_gap_pct=Decimal("0.0"),
        order_size_mode="CONTRACTS",
        order_size_value=Decimal("1"),
        leverage=1,
    )
    bot_eth = make_bot(Decimal("1700.00"), strategy_config=cfg_exact)
    bot_eth.symbol = "ETHUSD"
    bot_eth.product_id = 3136
    buys_eth = build_desired_buy_slots(bot_eth, [], Decimal("100000"), eth, preserve_existing=False)
    sells_eth = build_desired_sell_slots(bot_eth, 5, eth, preserve_existing=False)
    assert buys_eth[0].target_price_usd == Decimal("1697.45")
    assert buys_eth[1].target_price_usd == floor_to_tick(Decimal("1697.45") * Decimal("0.9985"), Decimal("0.05"))
    assert sells_eth[0].target_price_usd == Decimal("1702.55")
    assert sells_eth[1].target_price_usd == ceil_to_tick(Decimal("1702.55") * Decimal("1.0015"), Decimal("0.05"))

    # 2. Exact BTC 0.20% Dip / 0.20% Jump ($0.5 tick)
    cfg_btc = cfg_exact.model_copy(update={"buy_dip_pct": Decimal("0.002"), "sell_profit_pct": Decimal("0.002")})
    bot_btc = make_bot(Decimal("90000.0"), strategy_config=cfg_btc)
    buys_btc = build_desired_buy_slots(bot_btc, [], Decimal("100000"), btc, preserve_existing=False)
    sells_btc = build_desired_sell_slots(bot_btc, 5, btc, preserve_existing=False)
    assert buys_btc[0].target_price_usd == Decimal("89820.0")
    assert sells_btc[0].target_price_usd == Decimal("90180.0")

    # 3. Net Profit (+Fee & 18% GST) mode must push sell price strictly above 1702.55 and cover fees + GST
    from app.utils.decimal_math import calc_target_sell_price

    cfg_net = cfg_exact.model_copy(update={"tp_mode": "NET_AFTER_FEES_GST_FUNDING"})
    bot_net = make_bot(Decimal("1700.00"), strategy_config=cfg_net)
    bot_net.symbol = "ETHUSD"
    bot_net.product_id = 3136
    sells_net = build_desired_sell_slots(bot_net, 1, eth, preserve_existing=False)
    s1_net = sells_net[0].target_price_usd
    assert s1_net > Decimal("1702.55")

    entry_notional_inr = Decimal("1700.00") * Decimal("0.01") * bot_net.inr_conversion_rate
    entry_fee = (entry_notional_inr * eth.maker_commission_rate).quantize(Decimal("0.01"))
    entry_gst = (entry_fee * cfg_net.gst_rate).quantize(Decimal("0.01"))
    tp_with_entry_costs = calc_target_sell_price(
        entry_price_usd=Decimal("1700.00"),
        sell_profit_pct=Decimal("0.0015"),
        tick_size=eth.tick_size,
        contract_value=eth.contract_value,
        contracts=1,
        entry_fee_inr=entry_fee,
        entry_gst_inr=entry_gst,
        accrued_funding_inr=Decimal("0"),
        inr_rate=bot_net.inr_conversion_rate,
        exit_maker_rate=eth.maker_commission_rate,
        gst_rate=cfg_net.gst_rate,
        tp_mode="NET_AFTER_FEES_GST_FUNDING",
    )
    assert tp_with_entry_costs > Decimal("1702.55")
    exit_notional_inr = tp_with_entry_costs * Decimal("0.01") * bot_net.inr_conversion_rate
    exit_fee = (exit_notional_inr * eth.maker_commission_rate).quantize(Decimal("0.01"))
    exit_gst = (exit_fee * cfg_net.gst_rate).quantize(Decimal("0.01"))
    gross_inr, net_inr = calc_lot_net_pnl_inr(
        entry_price_usd=Decimal("1700.00"),
        exit_price_usd=tp_with_entry_costs,
        contracts=1,
        contract_value=Decimal("0.01"),
        inr_rate=bot_net.inr_conversion_rate,
        entry_fee_inr=entry_fee,
        entry_gst_inr=entry_gst,
        exit_fee_inr=exit_fee,
        exit_gst_inr=exit_gst,
        accrued_funding_inr=Decimal("0"),
    )
    assert gross_inr > net_inr
    assert net_inr >= (entry_notional_inr * Decimal("0.0015")).quantize(Decimal("0.01"))


def test_gap_auto_heal_and_partial_fill_center_preservation():
    """Verify 7x-8x buy/sell gaps auto-heal around C and partial fills do not shift C early."""
    from app.models.domain import GridOrderSlot, OrderSide

    slv = ProductSpec(
        product_id=99001,
        symbol="SLVONUSD",
        tick_size=Decimal("0.01"),
        contract_value=Decimal("0.1"),
    )
    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        exit_mode="FIXED_LIMIT_BOOK",
        buy_dip_pct=Decimal("0.001"),
        sell_profit_pct=Decimal("0.001"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_mode="CONTRACTS",
        order_size_value=Decimal("2"),
        leverage=1,
        grid_window_size=5,
    )
    bot = make_bot(Decimal("41.83"), strategy_config=cfg)
    bot.symbol = "SLVONUSD"
    bot.product_id = 99001

    # 1. Simulate the exact SLVONUSD 7x sell gap (C=$41.83 while S1..S5 stuck at $42.18..$42.38)
    bot.active_sell_orders = [
        GridOrderSlot(rung_index=i + 1, side=OrderSide.SELL, target_price_usd=px, size=2, state="open")
        for i, px in enumerate(
            [Decimal("42.18"), Decimal("42.23"), Decimal("42.28"), Decimal("42.33"), Decimal("42.38")]
        )
    ]
    healed_sells = build_desired_sell_slots(bot, sellable_contracts=39, product=slv, preserve_existing=True)
    assert [s.target_price_usd for s in healed_sells] == [
        Decimal("41.88"),
        Decimal("41.93"),
        Decimal("41.98"),
        Decimal("42.03"),
        Decimal("42.08"),
    ]

    # 2. Mirror buy gap when C jumped to $42.18 while buys stayed down at $41.78..$41.58
    bot.center_point_usd = Decimal("42.18")
    bot.active_buy_orders = [
        GridOrderSlot(rung_index=i + 1, side=OrderSide.BUY, target_price_usd=px, size=2, state="open")
        for i, px in enumerate(
            [Decimal("41.78"), Decimal("41.73"), Decimal("41.68"), Decimal("41.63"), Decimal("41.58")]
        )
    ]
    healed_buys = build_desired_buy_slots(bot, [], Decimal("100000"), slv, preserve_existing=True)
    assert [b.target_price_usd for b in healed_buys] == [
        Decimal("42.13"),
        Decimal("42.08"),
        Decimal("42.03"),
        Decimal("41.98"),
        Decimal("41.93"),
    ]

    # 3. Partial fill (1/2 cts) must keep C unchanged until the full buy completes so open order isn't cancelled
    bot_p = make_bot(Decimal("41.88"), strategy_config=cfg)
    bot_p.symbol = "SLVONUSD"
    bot_p.product_id = 99001
    lots_p: list[PositionLot] = []
    now = datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc)
    q_p = MarketQuote(symbol="SLVONUSD", ltp=Decimal("41.83"), mark_price=Decimal("41.83"), best_bid=Decimal("41.82"), best_ask=Decimal("41.83"))
    bot_p.active_buy_orders = build_desired_buy_slots(bot_p, lots_p, Decimal("100000"), slv, preserve_existing=False)
    bot_p.active_sell_orders = build_desired_sell_slots(bot_p, 10, slv, preserve_existing=False)
    assert bot_p.active_buy_orders[0].target_price_usd == Decimal("41.83")

    apply_buy_fill(bot_p, lots_p, Decimal("41.83"), 1, Decimal("0"), Decimal("0"), slv, q_p, "oid_p", "coid_p", now, is_partial=True)
    assert bot_p.center_point_usd == Decimal("41.88")
    still_buys = build_desired_buy_slots(bot_p, lots_p, Decimal("100000"), slv, preserve_existing=True)
    assert still_buys[0].target_price_usd == Decimal("41.83")

    apply_buy_fill(bot_p, lots_p, Decimal("41.83"), 1, Decimal("0"), Decimal("0"), slv, q_p, "oid_p", "coid_p", now + timedelta(seconds=1), is_partial=False)
    assert bot_p.center_point_usd == Decimal("41.83")
    assert bot_p.active_sell_orders[0].target_price_usd == Decimal("41.88")
    assert bot_p.active_buy_orders[0].target_price_usd == Decimal("41.78")

    # 4. Profit safety: bot-bought lot at $42.10 must never sell at $41.85 after C resets to $41.80,
    #    and mixed lots ($41.75 + $42.10) preserve open S1=$41.80 & S2=$42.15 cleanly with zero churn!
    bot_safe = make_bot(Decimal("41.80"), strategy_config=cfg)
    bot_safe.symbol = "SLVONUSD"
    bot_safe.product_id = 99001
    high_lot = PositionLot(
        lot_id="lot_high",
        bot_id=bot_safe.bot_id,
        sequence_no=1,
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="SLVONUSD",
        product_id=99001,
        contract_value=Decimal("0.1"),
        center_before_entry_usd=Decimal("42.15"),
        entry_price_usd=Decimal("42.10"),
        contracts=2,
        remaining_contracts=2,
        target_sell_price_usd=Decimal("42.15"),
        is_adopted=False,
    )
    safe_sells = build_desired_sell_slots(bot_safe, sellable_contracts=2, product=slv, preserve_existing=False, open_lots=[high_lot])
    assert len(safe_sells) == 1
    assert safe_sells[0].target_price_usd >= Decimal("42.15")

    low_lot = PositionLot(
        lot_id="lot_low",
        bot_id=bot_safe.bot_id,
        sequence_no=2,
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="SLVONUSD",
        product_id=99001,
        contract_value=Decimal("0.1"),
        center_before_entry_usd=Decimal("41.80"),
        entry_price_usd=Decimal("41.75"),
        contracts=2,
        remaining_contracts=2,
        target_sell_price_usd=Decimal("41.80"),
        is_adopted=False,
    )
    bot_safe.center_point_usd = Decimal("41.75")
    bot_safe.active_sell_orders = [
        GridOrderSlot(rung_index=1, side=OrderSide.SELL, target_price_usd=Decimal("41.80"), size=2, state="open", exchange_order_id="oid_s1"),
        GridOrderSlot(rung_index=2, side=OrderSide.SELL, target_price_usd=Decimal("42.15"), size=2, state="open", exchange_order_id="oid_s2"),
    ]
    mixed_preserved = build_desired_sell_slots(
        bot_safe, sellable_contracts=4, product=slv, preserve_existing=True, open_lots=[low_lot, high_lot]
    )
    assert [(s.target_price_usd, s.exchange_order_id) for s in mixed_preserved] == [
        (Decimal("41.80"), "oid_s1"),
        (Decimal("42.15"), "oid_s2"),
    ]

    # 5. Mixed cheap adopted lots ($3,731) + expensive bot-bought lot ($3,776.50) at C=$3,756.82 (XAUTUSD regression):
    #    Lowest-entry lot closes first so S1..S5 start cleanly at $3,760.58 (no 6x gap at $3,780.34),
    #    while the $3,776.50 bot-bought lot remains profit-protected >= $3,780.28 when only high cost lots remain.
    xaut = ProductSpec(
        product_id=99002,
        symbol="XAUTUSD",
        tick_size=Decimal("0.01"),
        contract_value=Decimal("0.001"),
    )
    x_cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        exit_mode="FIXED_LIMIT_BOOK",
        buy_dip_pct=Decimal("0.001"),
        sell_profit_pct=Decimal("0.001"),
        tp_mode="STRICT_GROSS_PCT",
        order_size_mode="CONTRACTS",
        order_size_value=Decimal("2"),
        leverage=1,
        grid_window_size=5,
    )
    bot_x = make_bot(Decimal("3756.82"), strategy_config=x_cfg)
    bot_x.symbol = "XAUTUSD"
    bot_x.product_id = 99002
    x_lots = [
        PositionLot(
            lot_id=f"x_ad_{i}",
            bot_id=bot_x.bot_id,
            sequence_no=i + 1,
            environment=EnvironmentProfile.INDIA_MAINNET,
            symbol="XAUTUSD",
            product_id=99002,
            contract_value=Decimal("0.001"),
            center_before_entry_usd=Decimal("3731.00"),
            entry_price_usd=Decimal("3731.00"),
            contracts=2,
            remaining_contracts=2,
            target_sell_price_usd=Decimal("3734.74"),
            is_adopted=True,
        )
        for i in range(5)
    ] + [
        PositionLot(
            lot_id="x_bot_high",
            bot_id=bot_x.bot_id,
            sequence_no=50,
            environment=EnvironmentProfile.INDIA_MAINNET,
            symbol="XAUTUSD",
            product_id=99002,
            contract_value=Decimal("0.001"),
            center_before_entry_usd=Decimal("3780.30"),
            entry_price_usd=Decimal("3776.50"),
            contracts=2,
            remaining_contracts=2,
            target_sell_price_usd=Decimal("3780.28"),
            is_adopted=False,
        )
    ]
    tight_sells = build_desired_sell_slots(bot_x, sellable_contracts=12, product=xaut, preserve_existing=False, open_lots=x_lots)
    assert [s.target_price_usd for s in tight_sells] == [
        Decimal("3760.58"),
        Decimal("3764.35"),
        Decimal("3768.12"),
        Decimal("3771.89"),
        Decimal("3775.67"),
    ]
    closed_lots, sell_ep = apply_recorded_grid_sell_fill(
        bot_x, x_lots, Decimal("3760.58"), 2, Decimal("0"), Decimal("0"), xaut, now, is_partial=False
    )
    assert all(l.is_adopted for l in closed_lots)
    assert sell_ep.net_pnl_inr > Decimal("0")
    assert next(l for l in x_lots if l.lot_id == "x_bot_high").remaining_contracts == 2
    high_only_sells = build_desired_sell_slots(
        bot_x,
        sellable_contracts=2,
        product=xaut,
        preserve_existing=False,
        open_lots=[l for l in x_lots if l.lot_id == "x_bot_high"],
    )
    assert high_only_sells[0].target_price_usd >= Decimal("3780.28")
