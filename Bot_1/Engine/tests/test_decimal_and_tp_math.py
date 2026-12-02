"""Unit tests for Decimal arithmetic, tick rounding, Net-after-fees/GST/funding TP, and 1x liquidation."""

from decimal import Decimal

from app.utils.decimal_math import (
    calc_estimated_liquidation_price,
    calc_lot_net_pnl_inr,
    calc_order_contracts,
    calc_target_sell_price,
    ceil_to_tick,
    floor_to_tick,
)


def test_tick_rounding_invariants():
    tick = Decimal("0.5")
    assert floor_to_tick(Decimal("89550.49"), tick) == Decimal("89550.0")
    assert ceil_to_tick(Decimal("89550.01"), tick) == Decimal("89550.5")


def test_500_to_510_strict_gross_and_net_tp():
    # Strict gross 2% on 500 -> exactly 510
    tp_gross = calc_target_sell_price(
        entry_price_usd=Decimal("500"),
        sell_profit_pct=Decimal("0.02"),
        tick_size=Decimal("0.5"),
        contract_value=Decimal("0.001"),
        contracts=10,
        tp_mode="STRICT_GROSS_PCT",
    )
    assert tp_gross == Decimal("510.0")

    # Net after Maker+18% GST & funding guarantees >= 2% true net INR profit!
    entry_fee_inr = Decimal("8.50")
    entry_gst_inr = Decimal("1.53")
    funding_inr = Decimal("20.00")
    tp_net = calc_target_sell_price(
        entry_price_usd=Decimal("500"),
        sell_profit_pct=Decimal("0.02"),
        tick_size=Decimal("0.5"),
        contract_value=Decimal("0.001"),
        contracts=100,
        entry_fee_inr=entry_fee_inr,
        entry_gst_inr=entry_gst_inr,
        accrued_funding_inr=funding_inr,
        inr_rate=Decimal("85"),
        tp_mode="NET_AFTER_FEES_GST_FUNDING",
    )
    assert tp_net > Decimal("510.0")

    exit_notional_inr = tp_net * Decimal("100") * Decimal("0.001") * Decimal("85")
    exit_fee_inr = (exit_notional_inr * Decimal("0.0002")).quantize(Decimal("0.01"))
    exit_gst_inr = (exit_fee_inr * Decimal("0.18")).quantize(Decimal("0.01"))
    _, net_pnl = calc_lot_net_pnl_inr(
        Decimal("500"), tp_net, 100, Decimal("0.001"), Decimal("85"),
        entry_fee_inr, entry_gst_inr, exit_fee_inr, exit_gst_inr, funding_inr,
    )
    min_required_profit_inr = Decimal("500") * Decimal("100") * Decimal("0.001") * Decimal("85") * Decimal("0.02")
    assert net_pnl >= min_required_profit_inr


def test_1x_zero_borrow_liquidation_near_zero():
    liq = calc_estimated_liquidation_price(
        blended_avg_entry_usd=Decimal("90000"),
        leverage=1,
        extra_wallet_buffer_inr=Decimal("0"),
        total_contracts=10,
        contract_value=Decimal("0.001"),
    )
    assert liq == Decimal("0")


def test_order_size_conversions():
    assert calc_order_contracts("CONTRACTS", Decimal("10"), Decimal("90000"), Decimal("0.001")) == 10
    assert calc_order_contracts("BASE_COIN", Decimal("0.015"), Decimal("90000"), Decimal("0.001")) == 15
    assert calc_order_contracts("USD_NOTIONAL", Decimal("900"), Decimal("90000"), Decimal("0.001")) == 10
