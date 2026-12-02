"""Tests for Dip-to-Exhaustion Simulator, Target-Crash Lot Sizing, and Historical Backtester."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.core.backtest_runner import run_backtest
from app.core.dip_simulator import simulate_dip_ladder
from app.models.domain import ProductSpec, SafeguardsConfig, StrategyConfig


def test_dip_ladder_exhaustion_and_crash_sizing():
    prod = ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))
    cfg = StrategyConfig(
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        order_size_value=Decimal("1"),
        leverage=1,
        funding_cushion_pct=Decimal("0.05"),
    )
    sim = simulate_dip_ladder(Decimal("90000"), Decimal("200000"), cfg, prod)
    assert sim["max_steps_affordable"] > 20
    assert Decimal(sim["est_liquidation_at_exhaustion_usd"]) == Decimal("0")
    assert sim["suggested_lot_for_50pct_crash"] >= 1
    assert sim["funding_runway_days_at_full_load"] is not None


def test_backtest_oscillating_market_produces_profit():
    prod = ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))
    cfg = StrategyConfig(
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        tp_mode="NET_AFTER_FEES_GST_FUNDING",
        order_size_value=Decimal("2"),
        leverage=1,
        safeguards=SafeguardsConfig(min_seconds_between_buys=0),
    )
    start = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    # Synthetic oscillating price wave between 90,000 -> 88,500 -> 90,500 over 20 bars
    prices = [90000, 89000, 90200, 89100, 88100, 89200, 90300, 89300, 90400, 89200, 90500]
    candles = []
    for idx, p in enumerate(prices):
        t = start + timedelta(hours=idx)
        candles.append({
            "time": int(t.timestamp()),
            "open": p,
            "high": p + 200,
            "low": p - 200,
            "close": p,
        })

    res = run_backtest(candles, prod, cfg, Decimal("300000"))
    assert res["total_buys"] >= 3
    assert res["completed_profitable_sells"] >= 3
    assert Decimal(res["net_realized_profit_inr"]) > Decimal("0")


def test_backtest_profit_floor_mode_and_low_budget_note():
    prod = ProductSpec(product_id=27, symbol="BTCUSD", tick_size=Decimal("0.5"), contract_value=Decimal("0.001"))
    cfg_pf = StrategyConfig(
        strategy_mode="PROFIT_FLOOR_LOTS",
        buy_dip_pct=Decimal("0.01"),
        sell_profit_pct=Decimal("0.01"),
        order_size_value=Decimal("1"),
        leverage=1,
    )
    start = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    candles = [
        {"time": int((start + timedelta(hours=i)).timestamp()), "open": p, "high": p + 100, "low": p - 100, "close": p}
        for i, p in enumerate([61000, 60000, 61000])
    ]
    low = run_backtest(candles, prod, cfg_pf, Decimal("4500"))
    assert low["total_buys"] == 0
    assert low["diagnostic_note"] is not None
    assert Decimal(low["min_step_cost_inr"]) > Decimal("4500")

    sim_low = simulate_dip_ladder(Decimal("61000"), Decimal("4500"), cfg_pf, prod)
    assert sim_low["max_steps_affordable"] == 0
    assert sim_low["diagnostic_note"] is not None
