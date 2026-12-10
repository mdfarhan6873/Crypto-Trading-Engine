"""Integration tests for Live Delta Exchange reconciler, sliding grid, FastAPI routes & resilience."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.adapters.delta_rest import DeltaRestAdapter
from app.core.orchestrator import BotOrchestrator
from app.core.reconciler import bot_order_prefix, build_client_order_id, reconcile_bot_with_exchange
from app.db.client import RedisManager
from app.db.repositories import TradingRepository
from app.main import app
from app.models.domain import (
    BotDocument,
    BotStatus,
    EnvironmentProfile,
    MarketQuote,
    ProductSpec,
    SafeguardsConfig,
    StrategyConfig,
)
from tests.fake_delta_exchange import FakeDeltaExchangeAdapter


async def _push_quote(orch: BotOrchestrator, adapter: FakeDeltaExchangeAdapter, quote: MarketQuote) -> None:
    """Simulate a real Delta Exchange WS tick + matching-engine fill stream on INDIA_MAINNET."""
    for fill in adapter.update_market_quote(quote):
        await orch._process_exchange_fill(EnvironmentProfile.INDIA_MAINNET, fill)
    await orch.handle_market_quote(quote, source_env=EnvironmentProfile.INDIA_MAINNET)


@pytest.mark.asyncio
async def test_paper_exchange_single_position_add_subtract_and_reconcile():
    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
    prod = adapter.products[27]
    repo = TradingRepository(redis=None)

    await adapter.set_leverage(27, 1)
    q0 = MarketQuote(symbol="BTCUSD", ltp=Decimal("90000"), mark_price=Decimal("90000"), best_bid=Decimal("89995"), best_ask=Decimal("90000"))
    adapter.update_market_quote(q0)

    bot = BotDocument(
        bot_id="bot_live01",
        name="Live BTC",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("90000"),
        center_point_usd=Decimal("90000"),
        strategy_config=StrategyConfig(
            buy_dip_pct=Decimal("0.01"),
            sell_profit_pct=Decimal("0.01"),
            order_size_value=Decimal("2"),
            leverage=1,
            safeguards=SafeguardsConfig(min_seconds_between_buys=0),
        ),
    )
    await repo.save_bot(bot)

    # Place resting buy at 89100 and dip market to 89100
    coid = build_client_order_id("bot_live01", 1, "buy")
    await adapter.place_order(27, 2, "buy", Decimal("89100"), coid, post_only=True)
    fills1 = adapter.update_market_quote(
        MarketQuote(symbol="BTCUSD", ltp=Decimal("89100"), mark_price=Decimal("89100"), best_bid=Decimal("89095"), best_ask=Decimal("89100"))
    )
    assert len(fills1) == 1
    pos = await adapter.get_position(27)
    assert pos is not None and pos["size"] == 2

    # Reconciler picks up fill & places paired reduce_only sell; restarting twice is idempotent
    r1 = await reconcile_bot_with_exchange(bot, repo, adapter, prod, run_startup_catchup=False)
    r2 = await reconcile_bot_with_exchange(bot, repo, adapter, prod, run_startup_catchup=False)
    assert r1["missed_fills_applied"] == 1
    assert r1["restored_sells"] == 1
    assert r2["missed_fills_applied"] == 0  # idempotent on second run!


def test_fastapi_diagnostics_and_bot_lifecycle(monkeypatch):
    """Verify FastAPI Live control plane, diagnostics JSON & multi-coin Live bots."""
    async def noop_connect(self):
        self.connected = False
        self.last_error = "Isolated unit test mode"

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        mock_adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        mock_adapter.update_market_quote(MarketQuote(symbol="BTCUSD", ltp=Decimal("90000"), mark_price=Decimal("90000"), best_bid=Decimal("89995"), best_ask=Decimal("90000")))
        app.state.orchestrator.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = mock_adapter

        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["environment"] == "INDIA_MAINNET"
        assert "redis" in health.json()

        diag = client.get("/api/v1/system/diagnostics")
        assert diag.status_code == 200
        assert "delta_exchange" in diag.json()
        assert "redis" in diag.json()

        sim = client.post(
            "/api/v1/bots/simulate-dip-ladder",
            json={"symbol": "BTCUSD", "start_price_usd": "90000", "wallet_inr": "200000"},
        )
        assert sim.status_code == 200
        assert sim.json()["max_steps_affordable"] > 0

        # Non-live environments are strictly rejected
        bad_env = client.post(
            "/api/v1/bots",
            json={
                "name": "Legacy Paper",
                "symbol": "BTCUSD",
                "environment": "PAPER_SIM",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "90000",
            },
        )
        assert bad_env.status_code == 422

        # Create multi-coin Live bots with different rules
        b1 = client.post(
            "/api/v1/bots",
            json={
                "name": "BTC Live",
                "symbol": "BTCUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "90000",
                "max_buy_price_usd": "105000",
            },
        )
        assert b1.status_code == 200
        bot_id = b1.json()["bot"]["bot_id"]

        b2 = client.post(
            "/api/v1/bots",
            json={
                "name": "ETH Live",
                "symbol": "ETHUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "3200",
                "strategy_config": {"buy_dip_pct": "0.015", "sell_profit_pct": "0.02"},
            },
        )
        assert b2.status_code == 200

        lst = client.get("/api/v1/bots")
        assert lst.status_code == 200
        assert len(lst.json()["bots"]) >= 2

        pause = client.post(f"/api/v1/bots/{bot_id}/pause")
        assert pause.status_code == 200
        assert pause.json()["bot"]["status"] == "PAUSED"

        detail = client.get(f"/api/v1/bots/{bot_id}")
        assert detail.status_code == 200
        d_json = detail.json()
        assert "exchange_open_orders" in d_json
        assert "trades" in d_json
        assert "pnl_ledger" in d_json

        adj = client.post(
            f"/api/v1/bots/{bot_id}/adjust-params",
            json={"buy_dip_pct": "0.01", "sell_profit_pct": "0.012", "leverage": 3},
        )
        assert adj.status_code == 200
        assert adj.json()["bot"]["strategy_config"]["leverage"] == 3

        acct = client.get("/api/v1/account/overview?environment=INDIA_MAINNET")
        assert acct.status_code == 200
        assert "wallet" in acct.json()
        assert "holdings" in acct.json()

        # Stop Bot (alias /stop and /cancel)
        stopped = client.post(f"/api/v1/bots/{bot_id}/stop")
        assert stopped.status_code == 200
        assert stopped.json()["bot"]["status"] == "STOPPED"

        # Delete Bot cleanly removes bot and lots/orders
        deleted = client.delete(f"/api/v1/bots/{bot_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        missing = client.get(f"/api/v1/bots/{bot_id}")
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_orchestrator_immediate_fill_no_deadlock_and_unique_prefixes():
    """Verify full Live tick -> immediate buy fill -> resting TP sell -> profit sell unwinds to 0 with no deadlock."""
    assert bot_order_prefix("bot_btcusd_aaa111") != bot_order_prefix("bot_btcusd_bbb222")

    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch.has_leader_lock = True
    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
    orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter  # type: ignore[assignment]

    bot = BotDocument(
        bot_id="bot_btcusd_e2e001",
        name="E2E BTC Live",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("90000"),
        center_point_usd=Decimal("90000"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            exit_mode="FIXED_LIMIT_BOOK",
            buy_dip_pct=Decimal("0.01"),
            sell_profit_pct=Decimal("0.01"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_value=Decimal("2"),
            leverage=1,
            grid_window_size=1,
            safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
        ),
    )
    await repo.save_bot(bot)

    # Tick 1: Market dips straight to 89100 -> immediate crossing buy fill (must NOT deadlock!)
    await _push_quote(
        orch,
        adapter,
        MarketQuote(
            symbol="BTCUSD",
            ltp=Decimal("89100"),
            mark_price=Decimal("89100"),
            best_bid=Decimal("89099"),
            best_ask=Decimal("89100"),
        ),
    )
    after_buy = await repo.get_bot("bot_btcusd_e2e001")
    assert after_buy is not None
    assert after_buy.exchange_net_position.net_contracts == 2
    assert after_buy.status == BotStatus.HOLDING_ACTIVE
    assert after_buy.active_sell_orders and after_buy.active_sell_orders[0].exchange_order_id

    # Tick 2: Market rebounds to 90100 -> resting reduce_only sell @ 90000 fills, NetContracts -> 0 (ARMED_FLAT)
    await _push_quote(
        orch,
        adapter,
        MarketQuote(
            symbol="BTCUSD",
            ltp=Decimal("90100"),
            mark_price=Decimal("90100"),
            best_bid=Decimal("90100"),
            best_ask=Decimal("90101"),
        ),
    )
    after_sell = await repo.get_bot("bot_btcusd_e2e001")
    assert after_sell is not None
    assert after_sell.exchange_net_position.net_contracts == 0
    assert after_sell.status == BotStatus.ARMED_FLAT
    assert after_sell.stats_inr.net_realized_pnl_inr > Decimal("0")


@pytest.mark.asyncio
async def test_reconcile_adopts_preexisting_20_lots_and_delta_wallet_usd_fallback():
    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
    prod = adapter.products[27]
    repo = TradingRepository(redis=None)
    # Pre-existing manual exchange holding of 20 contracts @ $58,000 before bot even starts
    adapter.positions[27] = {
        "size": 20,
        "entry_price": Decimal("58000"),
        "margin_inr": Decimal("98600"),
    }
    q0 = MarketQuote(
        symbol="BTCUSD",
        ltp=Decimal("59000"),
        mark_price=Decimal("59000"),
        best_bid=Decimal("58999.5"),
        best_ask=Decimal("59000"),
    )
    adapter.update_market_quote(q0)

    bot = BotDocument(
        bot_id="bot_adopt20",
        name="Adopt 20 Lots BTC",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("59000"),
        center_point_usd=Decimal("59000"),
        strategy_config=StrategyConfig(
            buy_dip_pct=Decimal("0.01"),
            sell_profit_pct=Decimal("0.01"),
            order_size_value=Decimal("1"),
            leverage=1,
            allow_buy_above_lowest_open=True,
        ),
    )
    await repo.save_bot(bot)

    res = await reconcile_bot_with_exchange(bot, repo, adapter, prod, run_startup_catchup=False)
    assert res["adopted_contracts"] == 20
    assert bot.exchange_net_position.net_contracts == 20
    assert bot.status == BotStatus.HOLDING_ACTIVE

    lots = await repo.list_lots("bot_adopt20", only_open=True)
    assert len(lots) == 20
    assert res["restored_sells"] >= 1

    # Verify DeltaRestAdapter wallet conversion prefers non-zero USD over empty INR row
    rest = DeltaRestAdapter(rest_url="https://api.india.delta.exchange")

    async def fake_request(method, path, params=None, body=None, private=False, use_cdn=False):
        return [
            {"asset_symbol": "INR", "available_balance": "0", "balance": "0"},
            {"asset_symbol": "USD", "available_balance": "10", "balance": "100"},
        ]

    rest._request = fake_request  # type: ignore[method-assign]
    avail, bal = await rest.get_wallet_balance_inr()
    assert avail == Decimal("850")
    assert bal == Decimal("8500")

    # Verify change_margin converts INR -> USD cleanly when submitting to Delta REST
    captured_margin = {}
    async def fake_margin_req(method, path, params=None, body=None, private=False, use_cdn=False):
        captured_margin.update(body or {})
        return {"margin": body.get("delta_margin")}

    rest._request = fake_margin_req  # type: ignore[method-assign]
    await rest.change_margin(27, Decimal("850"))
    await rest.close()
    assert captured_margin["delta_margin"] == "10"


@pytest.mark.asyncio
async def test_orchestrator_sliding_5x5_window_lifecycle():
    """End-to-end 5x5 Sliding Window Grid: 5S/5B initial placement, B1 dip shift (drops S5, prepends prev_C S1), S1 jump shift (drops B5, prepends prev_C B1)."""
    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch.has_leader_lock = True

    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("600000"))
    orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter  # type: ignore[assignment]
    adapter.positions[27] = {
        "size": 6,
        "entry_price": Decimal("60000"),
        "margin_inr": Decimal("30600"),
    }
    q0 = MarketQuote(
        symbol="BTCUSD",
        ltp=Decimal("60000"),
        mark_price=Decimal("60000"),
        best_bid=Decimal("59999"),
        best_ask=Decimal("60000"),
    )
    adapter.update_market_quote(q0)

    bot = BotDocument(
        bot_id="bot_win5x5_e2e",
        name="5x5 Window BTC",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("60000"),
        center_point_usd=Decimal("60000"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            buy_dip_pct=Decimal("0.01"),
            sell_profit_pct=Decimal("0.01"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
            safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
        ),
    )
    await repo.save_bot(bot)

    await reconcile_bot_with_exchange(bot, repo, adapter, adapter.products[27], run_startup_catchup=False)
    await _push_quote(orch, adapter, q0)

    oo0 = await adapter.get_open_orders(27)
    sells0 = sorted([Decimal(str(o["limit_price"])) for o in oo0 if o["side"] == "sell"])
    buys0 = sorted([Decimal(str(o["limit_price"])) for o in oo0 if o["side"] == "buy"], reverse=True)
    assert sells0 == [Decimal("60600"), Decimal("61206"), Decimal("61818.5"), Decimal("62437"), Decimal("63061.5")]
    assert buys0 == [Decimal("59400"), Decimal("58806"), Decimal("58217.5"), Decimal("57635"), Decimal("57058.5")]

    # Price dips to B1 (59400) -> fills B1, shifts C=59400, cancels top S5 (63061.5), places S1 at prev_C (60000)
    await _push_quote(
        orch,
        adapter,
        MarketQuote(symbol="BTCUSD", ltp=Decimal("59400"), mark_price=Decimal("59400"), best_bid=Decimal("59399"), best_ask=Decimal("59400")),
    )
    after_buy = await repo.get_bot("bot_win5x5_e2e")
    oo1 = await adapter.get_open_orders(27)
    sells1 = sorted([Decimal(str(o["limit_price"])) for o in oo1 if o["side"] == "sell"])
    buys1 = sorted([Decimal(str(o["limit_price"])) for o in oo1 if o["side"] == "buy"], reverse=True)
    assert after_buy is not None
    assert after_buy.center_point_usd == Decimal("59400")
    assert after_buy.exchange_net_position.net_contracts == 7
    assert sells1 == [Decimal("60000"), Decimal("60600"), Decimal("61206"), Decimal("61818.5"), Decimal("62437")]
    assert len(buys1) == 5 and buys1[0] == Decimal("58806")

    # Price rebounds to S1 (prev_C = 60000) -> fills S1 with profit, shifts C=60000, removes B5, adds B1 at prev_C (59400), replenishes S5 (63061.5)
    await _push_quote(
        orch,
        adapter,
        MarketQuote(symbol="BTCUSD", ltp=Decimal("60000"), mark_price=Decimal("60000"), best_bid=Decimal("60000"), best_ask=Decimal("60001")),
    )
    after_sell = await repo.get_bot("bot_win5x5_e2e")
    oo2 = await adapter.get_open_orders(27)
    sells2 = sorted([Decimal(str(o["limit_price"])) for o in oo2 if o["side"] == "sell"])
    buys2 = sorted([Decimal(str(o["limit_price"])) for o in oo2 if o["side"] == "buy"], reverse=True)
    assert after_sell is not None
    assert after_sell.center_point_usd == Decimal("60000")
    assert after_sell.exchange_net_position.net_contracts == 6
    assert after_sell.stats_inr.net_realized_pnl_inr > Decimal("0")
    assert sells2 == [Decimal("60600"), Decimal("61206"), Decimal("61818.5"), Decimal("62437"), Decimal("63061.5")]
    assert buys2 == [Decimal("59400"), Decimal("58806"), Decimal("58217.5"), Decimal("57635"), Decimal("57058.5")]


@pytest.mark.asyncio
async def test_delta_open_orders_filters_product_ids_and_unblocks_eth_sells():
    """Verify DeltaRestAdapter sends product_ids/states and local filter prevents other coins or pending stops from locking ETHUSD sells."""
    from datetime import datetime, timezone
    from app.adapters.delta_rest import DeltaRestAdapter
    from app.core.grid_sync import sync_sliding_grid_with_exchange
    from app.models.domain import LotStatus, PositionLot

    rest = DeltaRestAdapter(rest_url="https://api.india.delta.exchange")
    captured_params: dict[str, object] = {}

    async def fake_req(method, path, params=None, body=None, private=False, use_cdn=False):
        captured_params.update(params or {})
        return [
            {"id": "101", "product_id": 3136, "side": "buy", "state": "open", "size": 1},
            {"id": "202", "product_id": 9999, "side": "sell", "state": "pending", "reduce_only": True, "size": 6303, "stop_price": "0.75"},
        ]

    rest._request = fake_req  # type: ignore[method-assign]
    eth_orders = await rest.get_open_orders(product_id=3136)
    await rest.close()

    assert captured_params.get("product_ids") == "3136"
    assert "product_id" not in captured_params
    assert captured_params.get("states") == "open,pending"
    assert len(eth_orders) == 1 and eth_orders[0]["id"] == "101"

    # Now verify sync_sliding_grid_with_exchange ignores both foreign product_ids and pending conditional stop-loss on 3 held ETH lots
    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("100000"))
    prod = adapter.products[3136]
    repo = TradingRepository(redis=None)
    adapter.positions[3136] = {"size": 3, "entry_price": Decimal("1712.92"), "margin_inr": Decimal("5150")}
    q = MarketQuote(symbol="ETHUSD", ltp=Decimal("1714.95"), mark_price=Decimal("1714.95"), best_bid=Decimal("1714.80"), best_ask=Decimal("1714.95"))
    adapter.update_market_quote(q)

    bot = BotDocument(
        bot_id="bot_eth_3lots",
        name="ETH 3 Lots",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1714.95"),
        center_point_usd=Decimal("1714.95"),
        last_safeguard_reason="EXTERNAL_REDUCE_ONLY_ORDERS_LOCK_POSITION",
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            buy_dip_pct=Decimal("0.0015"),
            sell_profit_pct=Decimal("0.0015"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    await repo.save_bot(bot)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    open_lots = [
        PositionLot(
            lot_id=f"lot_{i}",
            bot_id=bot.bot_id,
            environment=EnvironmentProfile.INDIA_MAINNET,
            sequence_no=i,
            symbol="ETHUSD",
            product_id=3136,
            contract_value=prod.contract_value,
            center_before_entry_usd=Decimal("1714.95"),
            entry_price_usd=Decimal("1712.92"),
            contracts=1,
            remaining_contracts=1,
            target_sell_price_usd=Decimal("1717.55"),
            status=LotStatus.OPEN_ACTIVE,
            opened_at=now,
        )
        for i in (1, 2, 3)
    ]

    foreign_and_stop_orders = [
        {"id": "ext_xai", "product_id": 8888, "side": "sell", "state": "open", "reduce_only": True, "size": 233, "unfilled_size": 233},
        {"id": "eth_sl", "product_id": 3136, "side": "sell", "state": "pending", "reduce_only": True, "size": 3, "unfilled_size": 3, "stop_price": "1650"},
    ]
    res = await sync_sliding_grid_with_exchange(
        bot=bot,
        open_lots=open_lots,
        repo=repo,
        adapter=adapter,
        product=prod,
        quote=q,
        book=None,
        exchange_open_orders=foreign_and_stop_orders,
        exch_long_qty=3,
        wallet_avail_inr=Decimal("100000"),
        now=now,
    )
    assert res["placed_sells"] == 3
    assert len(bot.active_sell_orders) == 3
    assert bot.last_safeguard_reason is None


@pytest.mark.asyncio
async def test_zero_extra_cancels_and_reconcile_waits_for_lagging_fill():
    """
    Verify:
    1) Steady-state & fill-shift keep ALL resting middle order IDs untouched on exchange (only 1 tail cancel max).
    2) fresh_wallet_cb is called at most ONCE per multi-rung buy placement cycle.
    3) reconciler waits cleanly (no duplicate sell, no EXTERNAL_CLOSE_SYNCED) if S1 shows closed on Delta before /v2/fills indexes.
    """
    from datetime import datetime, timezone
    from app.core.grid_sync import sync_sliding_grid_with_exchange
    from app.models.domain import LotStatus, PositionLot

    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch.has_leader_lock = True

    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("600000"))
    orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter  # type: ignore[assignment]
    adapter.positions[3136] = {"size": 6, "entry_price": Decimal("1700"), "margin_inr": Decimal("10000")}
    q0 = MarketQuote(
        symbol="ETHUSD",
        ltp=Decimal("1700"),
        mark_price=Decimal("1700"),
        best_bid=Decimal("1699.95"),
        best_ask=Decimal("1700.00"),
    )
    adapter.update_market_quote(q0)
    prod = adapter.products[3136]

    bot = BotDocument(
        bot_id="bot_eth_nocancel",
        name="No Churn ETH",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1700"),
        center_point_usd=Decimal("1700"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            buy_dip_pct=Decimal("0.0015"),
            sell_profit_pct=Decimal("0.0015"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    await repo.save_bot(bot)
    now = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
    open_lots = [
        PositionLot(
            lot_id=f"lot_nc_{i}",
            bot_id=bot.bot_id,
            environment=EnvironmentProfile.INDIA_MAINNET,
            sequence_no=i,
            symbol="ETHUSD",
            product_id=3136,
            contract_value=prod.contract_value,
            center_before_entry_usd=Decimal("1700"),
            entry_price_usd=Decimal("1700"),
            contracts=1,
            remaining_contracts=1,
            target_sell_price_usd=Decimal("1702.55"),
            status=LotStatus.OPEN_ACTIVE,
            opened_at=now,
        )
        for i in range(1, 7)
    ]
    for l in open_lots:
        await repo.save_lot(l)

    wallet_calls = 0

    async def count_wallet() -> Decimal:
        nonlocal wallet_calls
        wallet_calls += 1
        return Decimal("600000")

    res0 = await sync_sliding_grid_with_exchange(
        bot=bot,
        open_lots=open_lots,
        repo=repo,
        adapter=adapter,
        product=prod,
        quote=q0,
        book=None,
        exchange_open_orders=[],
        exch_long_qty=6,
        wallet_avail_inr=Decimal("600000"),
        now=now,
        fresh_wallet_cb=count_wallet,
    )
    assert res0["placed_sells"] == 5 and res0["placed_buys"] == 5
    assert wallet_calls == 1

    orig_sell_oids = [s.exchange_order_id for s in bot.active_sell_orders]
    orig_buy_oids = [b.exchange_order_id for b in bot.active_buy_orders]
    b1_target = bot.active_buy_orders[0].target_price_usd

    # Intermediate tick -> zero REST sync needed, 0 cancels
    assert orch._grid_needs_exchange_sync(bot, open_lots, q0, True, False, Decimal("600000"), prod) is False
    oo_idle = await adapter.get_open_orders(3136)
    res_idle = await sync_sliding_grid_with_exchange(
        bot=bot,
        open_lots=open_lots,
        repo=repo,
        adapter=adapter,
        product=prod,
        quote=q0,
        book=None,
        exchange_open_orders=oo_idle,
        exch_long_qty=6,
        wallet_avail_inr=Decimal("600000"),
        now=now,
    )
    assert res_idle["cancelled_orders"] == 0 and res_idle["placed_buys"] == 0 and res_idle["placed_sells"] == 0

    # Price dips and fills B1 -> S1..S4 keep exact original OIDs, only S5 cancelled (1 total)
    await repo.save_bot(bot)
    await _push_quote(
        orch,
        adapter,
        MarketQuote(
            symbol="ETHUSD",
            ltp=b1_target,
            mark_price=b1_target,
            best_bid=b1_target - Decimal("0.05"),
            best_ask=b1_target,
        ),
    )
    after_b1 = await repo.get_bot(bot.bot_id)
    assert after_b1 is not None
    assert [s.exchange_order_id for s in after_b1.active_sell_orders[1:]] == orig_sell_oids[:4]
    assert [b.exchange_order_id for b in after_b1.active_buy_orders[:4]] == orig_buy_oids[1:]

    # Simulate /v2/fills lag: S1 closed on Delta and position dropped 7 -> 6 before fills returned
    from datetime import timedelta
    from app.core.reconciler import _SETTLEMENT_WAIT_SINCE

    s1_slot = after_b1.active_sell_orders[0]
    assert s1_slot.exchange_order_id and s1_slot.client_order_id
    adapter.open_orders[s1_slot.exchange_order_id].state = "closed"
    adapter.open_orders[s1_slot.exchange_order_id].unfilled_size = 0
    adapter.positions[3136]["size"] = 6
    orig_fills_fn = adapter.get_fills
    async def empty_fills(*args, **kwargs):
        return []
    adapter.get_fills = empty_fills  # type: ignore[method-assign]
    rec = await reconcile_bot_with_exchange(after_b1, repo, adapter, prod, run_startup_catchup=False)
    assert rec.get("status") == "waiting_fill_settlement"
    assert rec["restored_sells"] == 0
    assert rec["mismatch_detected"] is False

    # After 4s grace window elapses, reconciler must NOT stay stuck forever (must converge 7 -> 6!)
    coid_wait, ts_wait = _SETTLEMENT_WAIT_SINCE[after_b1.bot_id]
    _SETTLEMENT_WAIT_SINCE[after_b1.bot_id] = (coid_wait, ts_wait - timedelta(seconds=5))
    rec2 = await reconcile_bot_with_exchange(after_b1, repo, adapter, prod, run_startup_catchup=False)
    adapter.get_fills = orig_fills_fn  # type: ignore[method-assign]
    assert rec2["mismatch_detected"] is True
    after_sync = await repo.get_bot(after_b1.bot_id)
    assert after_sync is not None
    assert after_sync.exchange_net_position.net_contracts == 6

    # Also verify closed order is never double-counted even if REST returns numeric `id` different from WS `fill_id`
    closed_b1_coid = after_b1.active_buy_orders[0].client_order_id or "c_closed"
    from app.models.domain import OrderRecord, OrderSide
    await repo.save_order(
        OrderRecord(
            client_order_id=closed_b1_coid,
            exchange_order_id="oid_closed_99",
            bot_id=after_b1.bot_id,
            environment=EnvironmentProfile.INDIA_MAINNET,
            symbol="ETHUSD",
            product_id=3136,
            side=OrderSide.BUY,
            limit_price=Decimal("1695"),
            size=1,
            unfilled_size=0,
            state="closed",
        )
    )
    async def dup_id_fills(*args, **kwargs):
        return [
            {
                "id": 999888777,
                "order_id": "oid_closed_99",
                "client_order_id": closed_b1_coid,
                "side": "buy",
                "size": 1,
                "price": "1695",
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        ]
    adapter.get_fills = dup_id_fills  # type: ignore[method-assign]
    rec3 = await reconcile_bot_with_exchange(after_sync, repo, adapter, prod, run_startup_catchup=False)
    adapter.get_fills = orig_fills_fn  # type: ignore[method-assign]
    assert rec3["missed_fills_applied"] == 0


@pytest.mark.asyncio
async def test_ws_cancelled_no_reconcile_and_post_only_cancel_handling():
    """
    Verify:
    1) WS orders channel state='cancelled'/'rejected' NEVER triggers reconcile_bot_with_exchange.
    2) When best_ask <= B1 target_px on dip, grid_sync crosses cleanly (post_only=False) so B1 fills instead of post_only reject loops.
    """
    from datetime import datetime, timezone
    from app.core.grid_sync import sync_sliding_grid_with_exchange
    from app.models.domain import OrderRecord, OrderSide

    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch._running = True
    orch.has_leader_lock = True

    reconcile_calls = 0

    async def spy_reconcile(bot_id: str) -> None:
        nonlocal reconcile_calls
        reconcile_calls += 1

    orch._trigger_bot_reconcile = spy_reconcile  # type: ignore[method-assign]

    bot = BotDocument(
        bot_id="bot_ws_nocancel",
        name="WS Cancel Check",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1700"),
        center_point_usd=Decimal("1700"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            buy_dip_pct=Decimal("0.0015"),
            sell_profit_pct=Decimal("0.0015"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    await repo.save_bot(bot)
    await repo.save_order(
        OrderRecord(
            client_order_id="b1_test_c5",
            exchange_order_id="oid_b5",
            bot_id=bot.bot_id,
            environment=EnvironmentProfile.INDIA_MAINNET,
            symbol="ETHUSD",
            product_id=3136,
            side=OrderSide.BUY,
            limit_price=Decimal("1687"),
            size=1,
            unfilled_size=1,
            state="open",
        )
    )

    await orch.handle_private_event(
        EnvironmentProfile.INDIA_MAINNET,
        "orders",
        {"result": [{"id": "oid_b5", "client_order_id": "b1_test_c5", "state": "cancelled"}]},
    )
    assert reconcile_calls == 0

    # When ask has already crossed below B1 target, sync places crossing Buy (post_only=False)
    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("100000"))
    prod = adapter.products[3136]
    b1_target = Decimal("1697.45")
    q_dip = MarketQuote(
        symbol="ETHUSD",
        ltp=Decimal("1697.00"),
        mark_price=Decimal("1697.00"),
        best_bid=Decimal("1696.95"),
        best_ask=Decimal("1697.00"),
    )
    adapter.update_market_quote(q_dip)
    placed_flags: list[bool] = []
    orig_place = adapter.place_order

    async def spy_place(*args, **kwargs):
        if kwargs.get("side") == "buy" and kwargs.get("limit_price") == b1_target:
            placed_flags.append(bool(kwargs.get("post_only")))
        return await orig_place(*args, **kwargs)

    adapter.place_order = spy_place  # type: ignore[method-assign]
    await sync_sliding_grid_with_exchange(
        bot=bot,
        open_lots=[],
        repo=repo,
        adapter=adapter,
        product=prod,
        quote=q_dip,
        book=None,
        exchange_open_orders=[],
        exch_long_qty=0,
        wallet_avail_inr=Decimal("100000"),
        now=datetime(2026, 12, 1, 14, 10, tzinfo=timezone.utc),
    )
    adapter.place_order = orig_place  # type: ignore[method-assign]
    assert placed_flags and placed_flags[0] is False
    await orch.shutdown()


@pytest.mark.asyncio
async def test_direct_delta_time_filtered_history_and_orders_api(monkeypatch):
    """
    Verify:
    1) DeltaRestAdapter.get_orders_history and get_fills send product_ids, microsecond start_time/end_time, and follow meta.after pagination.
    2) GET /api/v1/bots/{bot_id}/history and /api/v1/trades/history return coin-specific orders_history + fills filtered by time range.
    """
    from datetime import timedelta

    rest = DeltaRestAdapter(rest_url="https://api.india.delta.exchange")
    calls: list[dict[str, object]] = []

    async def fake_env(method, path, params=None, body=None, private=False, use_cdn=False, return_envelope=False):
        calls.append({"path": path, "params": dict(params or {})})
        after = (params or {}).get("after")
        if after == "cursor_2":
            return {"result": [{"id": "o_p2", "product_id": 3136, "side": "sell", "size": 1, "unfilled_size": 0, "state": "closed"}], "meta": {}}
        return {
            "result": [{"id": "o_p1", "product_id": 3136, "side": "buy", "size": 1, "unfilled_size": 0, "state": "closed"}],
            "meta": {"after": "cursor_2"},
        }

    rest._request = fake_env  # type: ignore[method-assign]
    rows = await rest.get_orders_history(
        product_id=3136,
        page_size=10,
        start_time_us=1_700_000_000_000_000,
        end_time_us=1_700_003_600_000_000,
    )
    await rest.close()
    assert len(rows) == 2
    assert calls[0]["path"] == "/v2/orders/history"
    assert calls[0]["params"]["product_ids"] == "3136"
    assert calls[0]["params"]["start_time"] == 1_700_000_000_000_000
    assert calls[0]["params"]["end_time"] == 1_700_003_600_000_000
    assert calls[1]["params"]["after"] == "cursor_2"

    # API time-range filtering test using FastAPI + FakeDeltaExchangeAdapter
    async def noop_connect(self):
        self.connected = False
        self.last_error = "Isolated unit test mode"

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        adapter.update_market_quote(MarketQuote(symbol="BTCUSD", ltp=Decimal("90000"), mark_price=Decimal("90000"), best_bid=Decimal("89995"), best_ask=Decimal("90000")))
        orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        created = client.post(
            "/api/v1/bots",
            json={
                "name": "History Filter BTC",
                "symbol": "BTCUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "90000",
                "strategy_config": {"buy_dip_pct": "0.01", "sell_profit_pct": "0.01", "grid_window_size": 2},
            },
        )
        assert created.status_code == 200
        bot_id = created.json()["bot"]["bot_id"]

        q_dip = MarketQuote(symbol="BTCUSD", ltp=Decimal("89000"), mark_price=Decimal("89000"), best_bid=Decimal("88995"), best_ask=Decimal("89000"))
        await _push_quote(orch, adapter, q_dip)
        await adapter.place_order(27, 1, "buy", Decimal("87000"), "b1_cancel_test", post_only=True)
        await adapter.cancel_order(
            next(o.order_id for o in adapter.open_orders.values() if o.client_order_id == "b1_cancel_test"),
            27,
        )

        hist = client.get(f"/api/v1/bots/{bot_id}/history")
        assert hist.status_code == 200
        h_json = hist.json()
        assert h_json["symbol"] == "BTCUSD"
        assert h_json["source"] == "delta_exchange_live"
        assert len(h_json["trades"]) >= 1
        assert any(o["state"] == "cancelled" for o in h_json["orders_history"])

        future_start = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        empty_hist = client.get(f"/api/v1/bots/{bot_id}/history?start_ts={future_start}")
        assert empty_hist.status_code == 200
        assert empty_hist.json()["trades"] == []
        assert empty_hist.json()["orders_history"] == []


@pytest.mark.asyncio
async def test_redis_store_and_leader_lock_protocol():
    """Exercise all RedisManager & TradingRepository Redis code paths without requiring a live container."""
    from app.models.domain import OrderRecord, OrderSide, TradeFill

    class FakePipeline:
        def __init__(self, store: "FakeRedis") -> None:
            self.ops: list[tuple] = []
            self.store = store

        def set(self, k: str, v: str, ex: int | None = None):
            self.ops.append(("set", k, v, ex))
            return self

        async def execute(self):
            for _, k, v, _ in self.ops:
                self.store.kv[k] = v
            return [True] * len(self.ops)

    class FakeRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}
            self.hashes: dict[str, dict[str, str]] = {}

        async def ping(self):
            return True

        async def get(self, k: str):
            return self.kv.get(k)

        async def set(self, k: str, v: str, nx: bool = False, ex: int | None = None):
            if nx and k in self.kv:
                return None
            self.kv[k] = v
            return True

        async def expire(self, k: str, ttl: int):
            return k in self.kv

        async def delete(self, *keys: str):
            for k in keys:
                self.kv.pop(k, None)
                self.hashes.pop(k, None)
            return len(keys)

        async def hset(self, k: str, field: str | None = None, value: str | None = None, mapping: dict[str, str] | None = None):
            h = self.hashes.setdefault(k, {})
            if mapping:
                h.update(mapping)
            elif field is not None and value is not None:
                h[field] = value
            return 1

        async def hget(self, k: str, field: str):
            return self.hashes.get(k, {}).get(field)

        async def hgetall(self, k: str):
            return dict(self.hashes.get(k, {}))

        async def hdel(self, k: str, field: str):
            return 1 if self.hashes.get(k, {}).pop(field, None) is not None else 0

        async def hlen(self, k: str):
            return len(self.hashes.get(k, {}))

        async def llen(self, k: str):
            return len(self.lists.get(k, []))

        def pipeline(self):
            return FakePipeline(self)

        async def aclose(self):
            return None

    rm = RedisManager(url="redis://127.0.0.1:6379/0", prefix="bot1test")
    rm.client = FakeRedis()  # type: ignore[assignment]
    rm.connected = True

    diag = await rm.ping_diagnostics()
    assert diag["connected"] is True and diag["latency_ms"] is not None
    assert await rm.acquire_leader_lock(ttl_seconds=15) is True
    assert await rm.renew_leader_lock(ttl_seconds=15) is True

    repo = TradingRepository(redis=rm)
    bot = BotDocument(
        bot_id="bot_red_01",
        name="Redis ETH",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1700"),
        center_point_usd=Decimal("1700"),
    )
    await repo.save_bot(bot)
    # Clear local mem mirror to prove get_bot & list_bots read back accurately from Redis Hash
    repo._mem_bots.clear()
    loaded = await repo.get_bot("bot_red_01")
    assert loaded is not None and loaded.center_point_usd == Decimal("1700")
    assert len(await repo.list_bots()) == 1

    ord_rec = OrderRecord(
        client_order_id="b1_red_c1",
        exchange_order_id="eid_red_1",
        bot_id="bot_red_01",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        side=OrderSide.BUY,
        limit_price=Decimal("1697"),
        size=1,
        unfilled_size=1,
    )
    await repo.save_order(ord_rec)
    repo._mem_orders.clear()
    repo._mem_orders_by_eid.clear()
    found_ord = await repo.get_order_by_exchange_id("eid_red_1")
    assert found_ord is not None and found_ord.client_order_id == "b1_red_c1"

    tf = TradeFill(
        fill_id="fill_red_99",
        bot_id="bot_red_01",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        side=OrderSide.BUY,
        price_usd=Decimal("1697"),
        size=1,
    )
    assert await repo.record_trade_if_new(tf) is True
    assert await repo.record_trade_if_new(tf) is False  # atomic NX deduplication in Redis!

    assert await repo.delete_bot("bot_red_01") is True
    await rm.release_leader_lock()
    await rm.disconnect()


@pytest.mark.asyncio
async def test_stale_ws_quote_post_only_retry_and_waiting_trigger_ceiling():
    from app.core.center_engine import evaluate_tick_actions
    from app.core.grid_sync import sync_sliding_grid_with_exchange
    from app.models.domain import LotStatus, PositionLot

    adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
    eth = ProductSpec(
        product_id=3136,
        symbol="ETHUSD",
        tick_size=Decimal("0.05"),
        contract_value=Decimal("0.01"),
        maker_commission_rate=Decimal("0.0002"),
        taker_commission_rate=Decimal("0.0005"),
    )
    adapter.products[3136] = eth
    repo = TradingRepository(redis=None)
    now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)

    cfg = StrategyConfig(
        strategy_mode="RECORDED_POINT_GRID",
        exit_mode="FIXED_LIMIT_BOOK",
        buy_dip_pct=Decimal("0.0015"),
        sell_profit_pct=Decimal("0.0015"),
        tp_mode="STRICT_GROSS_PCT",
        min_open_gap_pct=Decimal("0.0"),
        order_size_mode="CONTRACTS",
        order_size_value=Decimal("1"),
        leverage=1,
        grid_window_size=2,
        safeguards=SafeguardsConfig(min_seconds_between_buys=0, max_entry_spread_pct=Decimal("0.05")),
    )
    bot = BotDocument(
        bot_id="bot_stale_ws",
        name="Stale Quote Grid",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1700.00"),
        center_point_usd=Decimal("1700.00"),
        strategy_config=cfg,
    )
    lot = PositionLot(
        lot_id="lot_stale_1",
        bot_id="bot_stale_ws",
        sequence_no=1,
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        contract_value=Decimal("0.01"),
        center_before_entry_usd=Decimal("1702.55"),
        entry_client_oid="b1_stale_1",
        entry_price_usd=Decimal("1700.00"),
        contracts=1,
        remaining_contracts=1,
        target_sell_price_usd=Decimal("1702.55"),
        status=LotStatus.OPEN_ACTIVE,
        opened_at=now,
        updated_at=now,
    )

    placed_calls: list[tuple[str, Decimal, bool]] = []
    oid_seq = 9000

    async def mock_place_order(
        product_id: int,
        side: str,
        size: int,
        limit_price: Decimal,
        client_order_id: str,
        post_only: bool = True,
        reduce_only: bool = False,
        order_type: str = "limit_order",
    ):
        nonlocal oid_seq
        placed_calls.append((side, Decimal(str(limit_price)), post_only))
        oid_seq += 1
        if post_only and side == "sell" and Decimal(str(limit_price)) == Decimal("1702.55"):
            return {
                "id": oid_seq,
                "state": "cancelled",
                "cancellation_reason": "post_only",
                "client_order_id": client_order_id,
                "limit_price": str(limit_price),
            }
        return {
            "id": oid_seq,
            "state": "open",
            "client_order_id": client_order_id,
            "limit_price": str(limit_price),
            "size": size,
            "unfilled_size": size,
        }

    adapter.place_order = mock_place_order  # type: ignore[method-assign]

    # Local WS quote lags far behind actual exchange market (best_bid=1699.95 while exchange crossed 1702.55)
    stale_quote = MarketQuote(
        symbol="ETHUSD",
        ltp=Decimal("1700.00"),
        mark_price=Decimal("1700.00"),
        best_bid=Decimal("1699.95"),
        best_ask=Decimal("1700.00"),
    )
    res = await sync_sliding_grid_with_exchange(
        bot=bot,
        open_lots=[lot],
        repo=repo,
        adapter=adapter,
        product=eth,
        quote=stale_quote,
        book=None,
        exchange_open_orders=[],
        exch_long_qty=1,
        wallet_avail_inr=Decimal("100000"),
        now=now,
    )
    # S1 at 1702.55 tried post_only=True then immediately retried at EXACT fixed 1702.55 with post_only=False
    assert ("sell", Decimal("1702.55"), True) in placed_calls
    assert ("sell", Decimal("1702.55"), False) in placed_calls
    assert res["placed_sells"] >= 1
    assert bot.active_sell_orders[0].target_price_usd == Decimal("1702.55")
    assert bot.active_buy_orders[0].target_price_usd == Decimal("1697.45")

    # Part B: WAITING_TRIGGER crossing above ceiling clamps Center Point C <= max_buy_price_usd
    bot_wait = BotDocument(
        bot_id="bot_wait_ceil",
        name="Trigger Clamp Bot",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        status=BotStatus.WAITING_TRIGGER,
        initial_start_ltp_usd=Decimal("1690.00"),
        center_point_usd=Decimal("1690.00"),
        trigger_start_price_usd=Decimal("1695.00"),
        max_buy_price_usd=Decimal("1700.00"),
        strategy_config=cfg,
    )
    gap_quote = MarketQuote(
        symbol="ETHUSD",
        ltp=Decimal("1720.00"),
        mark_price=Decimal("1720.00"),
        best_bid=Decimal("1719.95"),
        best_ask=Decimal("1720.00"),
    )
    plan = evaluate_tick_actions(bot_wait, [], gap_quote, None, eth, Decimal("100000"), now)
    assert plan.new_status != BotStatus.WAITING_TRIGGER
    assert bot_wait.center_point_usd == Decimal("1700.00")
    assert bot_wait.next_buy_price_usd is not None and bot_wait.next_buy_price_usd < Decimal("1700.00")


@pytest.mark.asyncio
async def test_live_hardening_private_ws_auth_and_rest_clock_sync():
    import email.utils
    import json
    import time
    import httpx
    from app.adapters.delta_ws import DeltaWebSocketManager

    # 1. Private WS auth rejection never falsely reports private_connected=True
    ws = DeltaWebSocketManager(ws_public_url="wss://example.com", ws_private_url="wss://example.com", api_key="k", api_secret="s")
    should_close_bad = await ws._handle_private_message(
        json.dumps({"type": "key-auth", "payload": {"status": "failed"}, "message": "Invalid signature"})
    )
    assert should_close_bad is True
    assert ws.private_connected is False
    assert ws.last_error and "Invalid signature" in ws.last_error

    should_close_ok = await ws._handle_private_message(
        json.dumps({"type": "key-auth", "payload": {"status": "authenticated"}})
    )
    assert should_close_ok is False
    assert ws.private_connected is True
    assert ws.last_error is None

    # 2. REST adapter auto-calibrates server clock offset from Date header & recovers from 401 expired_signature
    rest = DeltaRestAdapter(rest_url="https://api.india.delta.exchange", api_key="k", api_secret="s")
    req_timestamps: list[int] = []
    attempt = 0

    async def fake_http_request(method, url, headers=None, content=None):
        nonlocal attempt
        attempt += 1
        req_timestamps.append(int((headers or {})["timestamp"]))
        if attempt == 1:
            return httpx.Response(
                401,
                json={"error": {"code": "expired_signature", "message": "Signature expired"}},
                headers={"Date": email.utils.formatdate(time.time() + 60, usegmt=True)},
            )
        return httpx.Response(200, json={"success": True, "result": {"id": "profile_ok"}})

    rest._client.request = fake_http_request  # type: ignore[method-assign]
    profile = await rest.get_profile()
    await rest.close()
    assert profile["id"] == "profile_ok"
    assert attempt == 2
    assert 55 <= rest.server_time_offset_sec <= 65
    assert req_timestamps[1] - req_timestamps[0] >= 55


def test_live_hardening_vault_persistence_and_delta_fill_normalization(tmp_path):
    from app.api.routes_trades import normalize_delta_fill
    from app.utils.crypto import SecretVault

    key_path = tmp_path / ".bot1_vault.key"
    v1 = SecretVault("", key_file=key_path)
    cipher = v1.encrypt("delta_live_secret_123")
    # Fresh instance (simulates engine restart) reads persisted key file cleanly
    v2 = SecretVault("", key_file=key_path)
    assert v2.decrypt(cipher) == "delta_live_secret_123"

    # Real Delta Exchange /v2/fills payload has `commission` and NO `fee_inr` (must NOT crash!)
    eth = ProductSpec(product_id=3136, symbol="ETHUSD", tick_size=Decimal("0.05"), contract_value=Decimal("0.01"))
    raw_fill = {
        "id": "df_101",
        "order_id": "ord_99",
        "client_order_id": "b1_test_s0001_b0",
        "product_id": 3136,
        "product_symbol": "ETHUSD",
        "side": "buy",
        "price": "1700.00",
        "size": 1,
        "role": "maker",
        "commission": "0.01",
        "settling_asset_symbol": "USD",
        "created_at": 1700000000000000,
    }
    norm = normalize_delta_fill(raw_fill, EnvironmentProfile.INDIA_MAINNET, bot_id="bot_x", product=eth)
    assert Decimal(norm["fee_inr"]) > Decimal("0")
    assert Decimal(norm["gst_inr"]) > Decimal("0")


@pytest.mark.asyncio
async def test_live_hardening_nonblocking_coalescer_and_market_close_on_stop(monkeypatch):
    import asyncio

    # 1. Non-blocking coalescer handles rapid ticks cleanly & processes latest price
    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch._running = True
    orch.has_leader_lock = True
    seen_ltps: list[Decimal] = []

    async def slow_eval(bot_id: str, quote: MarketQuote) -> None:
        seen_ltps.append(quote.ltp)
        await asyncio.sleep(0.02)

    orch._evaluate_bot_on_quote = slow_eval  # type: ignore[method-assign]
    bot = BotDocument(
        bot_id="bot_coal",
        name="Coalesce ETH",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="ETHUSD",
        product_id=3136,
        initial_start_ltp_usd=Decimal("1700"),
        center_point_usd=Decimal("1700"),
    )
    await repo.save_bot(bot)

    for px in ("1701", "1702", "1703", "1704", "1705"):
        await orch.enqueue_market_quote(
            MarketQuote(symbol="ETHUSD", ltp=Decimal(px), mark_price=Decimal(px), best_bid=Decimal(px), best_ask=Decimal(px))
        )
    await asyncio.sleep(0.08)
    assert seen_ltps[-1] == Decimal("1705")
    assert len(seen_ltps) < 5
    await orch.shutdown()

    # 2. stop_bot(..., close_positions_at_market=True) submits real market_order reduce_only sell
    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        adapter.positions[3136] = {"size": 2, "entry_price": Decimal("1700"), "margin_inr": Decimal("3000")}
        adapter.update_market_quote(MarketQuote(symbol="ETHUSD", ltp=Decimal("1710"), mark_price=Decimal("1710"), best_bid=Decimal("1709.95"), best_ask=Decimal("1710")))
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        placed_orders: list[dict[str, object]] = []
        orig_place = adapter.place_order

        async def spy_place(**kwargs):
            placed_orders.append(dict(kwargs))
            return await orig_place(**kwargs)

        adapter.place_order = spy_place  # type: ignore[method-assign]
        res_create = client.post(
            "/api/v1/bots",
            json={"name": "Close Market Test", "symbol": "ETHUSD", "environment": "INDIA_MAINNET", "ltp_source": "MANUAL_START_LTP", "manual_start_ltp_usd": "1710"},
        )
        assert res_create.status_code == 200
        bid = res_create.json()["bot"]["bot_id"]

        res_stop = client.post(f"/api/v1/bots/{bid}/stop", json={"close_positions_at_market": True})
        assert res_stop.status_code == 200
        assert res_stop.json()["bot"]["status"] == "STOPPED"
        assert any(o.get("order_type") == "market_order" and o.get("reduce_only") is True and o.get("size") == 2 for o in placed_orders)
        pos_after = await adapter.get_position(3136)
        assert pos_after is None


@pytest.mark.asyncio
async def test_env_credentials_priority_over_stale_redis_and_save_roundtrip(tmp_path, monkeypatch):
    import app.config as cfg_mod

    env_file = tmp_path / ".env"
    env_file.write_text(
        "REDIS_URL=redis://127.0.0.1:6379/0\nDELTA_INDIA_API_KEY=env_key_12345\nDELTA_INDIA_API_SECRET=env_secret_67890\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "delta_india_api_key", "")
    monkeypatch.setattr(cfg_mod.settings, "delta_india_api_secret", "")

    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    # Seed a stale/older Redis credential record — .env MUST always win when present!
    await repo.save_credentials(
        EnvironmentProfile.INDIA_MAINNET,
        {
            "api_key_masked": "old...key",
            "api_key_encrypted": orch.vault.encrypt("old_redis_key"),
            "api_secret_encrypted": orch.vault.encrypt("old_redis_secret"),
        },
    )
    adapter = await orch.get_adapter(EnvironmentProfile.INDIA_MAINNET)
    assert getattr(adapter, "api_key", "") == "env_key_12345"
    assert getattr(adapter, "api_secret", "") == "env_secret_67890"

    # Updating .env dynamically reloads adapter credentials automatically
    assert cfg_mod.settings.save_live_credentials_to_env("new_env_key_99", "new_env_sec_99", env_path=env_file) is True
    assert "DELTA_INDIA_API_KEY=new_env_key_99" in env_file.read_text(encoding="utf-8")
    refreshed = await orch.get_adapter(EnvironmentProfile.INDIA_MAINNET)
    assert getattr(refreshed, "api_key", "") == "new_env_key_99"
    await refreshed.close()
    await orch.shutdown()


def test_dashboard_bearer_auth_http_ws_and_cors_trailing_slash(tmp_path, monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    import app.config as cfg_mod

    # 1. Verify CORS origin trailing-slash normalization
    norm = cfg_mod.Settings(allowed_origins="https://my-site.netlify.app/ , http://localhost:3001/")
    assert norm.cors_origins == ["https://my-site.netlify.app", "http://localhost:3001"]

    # 2. Configure isolated .env with DASHBOARD_AUTH_TOKEN
    env_file = tmp_path / ".env"
    env_file.write_text(
        "REDIS_URL=redis://127.0.0.1:6379/0\nDASHBOARD_AUTH_TOKEN=secret_tok_99\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "secret_tok_99")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        # Public /health succeeds (200) for Docker/Caddy probes without leaking runtime state
        h_locked = client.get("/api/v1/health")
        assert h_locked.status_code == 200
        assert h_locked.json()["auth_required"] is True
        assert h_locked.json()["locked"] is True

        h_unlocked = client.get("/api/v1/health", headers={"Authorization": "Bearer secret_tok_99"})
        assert h_unlocked.status_code == 200
        assert h_unlocked.json()["auth_required"] is True
        assert h_unlocked.json()["locked"] is False

        # Protected HTTP endpoints reject missing/bad token with 401 and accept valid Bearer / X-Engine-Token
        for path in (
            "/api/v1/bots",
            "/api/v1/trades/export.csv",
            "/api/v1/account/overview",
            "/api/v1/settings/credentials",
            "/api/v1/markets/products",
            "/api/v1/system/diagnostics",
        ):
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401

        assert client.get("/api/v1/bots", headers={"Authorization": "Bearer secret_tok_99"}).status_code == 200
        csv_res = client.get("/api/v1/trades/export.csv", headers={"X-Engine-Token": "secret_tok_99"})
        assert csv_res.status_code == 200
        assert "text/csv" in csv_res.headers.get("content-type", "")

        # WebSocket /api/v1/stream rejects missing or wrong token, accepts ?token=secret_tok_99
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/stream"):
                pass

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/stream?token=wrong"):
                pass

        with client.websocket_connect("/api/v1/stream?token=secret_tok_99"):
            pass


def test_refresh_orders_cancels_all_recenters_at_live_ltp_and_clears_funding_freeze(tmp_path, monkeypatch):
    import app.config as cfg_mod
    from app.models.domain import GridOrderSlot, OrderSide

    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        adapter.positions[3136] = {"size": 10, "entry_price": Decimal("1700.00"), "margin_inr": Decimal("5000")}
        adapter.update_market_quote(
            MarketQuote(
                symbol="ETHUSD",
                ltp=Decimal("1710.00"),
                mark_price=Decimal("1710.00"),
                best_bid=Decimal("1709.95"),
                best_ask=Decimal("1710.00"),
                funding_rate_8h=Decimal("0.0025"),
            )
        )
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        res_create = client.post(
            "/api/v1/bots",
            json={
                "name": "ETH Refresh & Unfreeze Test",
                "symbol": "ETHUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "1710.00",
                "strategy_config": {
                    "strategy_mode": "RECORDED_POINT_GRID",
                    "exit_mode": "FIXED_LIMIT_BOOK",
                    "buy_dip_pct": "0.005",
                    "sell_profit_pct": "0.005",
                    "tp_mode": "STRICT_GROSS_PCT",
                    "order_size_mode": "CONTRACTS",
                    "order_size_value": "1",
                    "leverage": 1,
                    "grid_window_size": 5,
                },
            },
        )
        assert res_create.status_code == 200
        bot_doc = res_create.json()["bot"]
        bid = bot_doc["bot_id"]

        # 1. High funding_rate_8h (0.25% > old 0.08% cap) MUST NOT freeze buys anymore
        assert bot_doc["status"] == "HOLDING_ACTIVE"
        assert bot_doc["last_safeguard_reason"] is None
        assert len(bot_doc["active_buy_orders"]) == 5

        # 2. Simulate legacy FUNDING_FREEZE persisted state + wide sell gap -> reconcile auto-recovers cleanly
        import asyncio

        async def _inject_legacy_freeze_and_gap():
            b = await api_orch.repo.get_bot(bid)
            assert b is not None
            b.status = BotStatus.FUNDING_FREEZE
            b.last_safeguard_reason = "EXTREME_POSITIVE_FUNDING_FREEZE"
            b.active_sell_orders = [
                GridOrderSlot(rung_index=1, side=OrderSide.SELL, target_price_usd=Decimal("1760.00"), size=1, state="open"),
            ]
            await api_orch.repo.save_bot(b)
            prod = api_orch.products["ETHUSD"]
            await reconcile_bot_with_exchange(b, api_orch.repo, adapter, prod, run_startup_catchup=False)
            return await api_orch.repo.get_bot(bid)

        healed_bot = asyncio.run(_inject_legacy_freeze_and_gap())
        assert healed_bot is not None
        assert healed_bot.status == BotStatus.HOLDING_ACTIVE
        assert healed_bot.last_safeguard_reason is None
        assert healed_bot.active_sell_orders[0].target_price_usd == Decimal("1718.55")

        # 3. Live market moves to $1725.00; POST /refresh-orders cancels all old open orders & re-centers C = $1725.00
        old_oids = {oid for oid, o in adapter.open_orders.items() if o.state == "open"}
        assert len(old_oids) == 10
        adapter.update_market_quote(
            MarketQuote(
                symbol="ETHUSD",
                ltp=Decimal("1725.00"),
                mark_price=Decimal("1725.00"),
                best_bid=Decimal("1724.95"),
                best_ask=Decimal("1725.00"),
                funding_rate_8h=Decimal("0.0025"),
            )
        )
        res_ref = client.post(f"/api/v1/bots/{bid}/refresh-orders")
        assert res_ref.status_code == 200
        body = res_ref.json()
        assert Decimal(body["new_center_usd"]) == Decimal("1725.00")
        assert Decimal(body["bot"]["center_point_usd"]) == Decimal("1725.00")
        assert body["cancelled_orders"] >= len(old_oids)
        assert body["placed_buys"] == 5
        assert body["placed_sells"] == 5
        # Every previously open order was cancelled and replaced with 10 fresh orders around $1725.00
        current_open_oids = {oid for oid, o in adapter.open_orders.items() if o.state == "open"}
        assert len(current_open_oids) == 10
        assert old_oids.isdisjoint(current_open_oids)
        assert Decimal(body["bot"]["next_buy_price_usd"]) == Decimal("1716.35")
        assert Decimal(body["bot"]["next_sell_price_usd"]) == Decimal("1733.65")

        res_det = client.get(f"/api/v1/bots/{bid}")
        assert res_det.status_code == 200
        assert any(ep["action"] == "REFRESH_RESET_GRID" for ep in res_det.json()["execution_points"])


def test_refresh_orders_settles_missed_fills_and_protects_bot_lot_cost_floor(tmp_path, monkeypatch):
    import asyncio
    import app.config as cfg_mod

    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        adapter.positions[3136] = {"size": 2, "entry_price": Decimal("1740.00"), "margin_inr": Decimal("500")}
        adapter.update_market_quote(
            MarketQuote(
                symbol="ETHUSD",
                ltp=Decimal("1740.00"),
                mark_price=Decimal("1740.00"),
                best_bid=Decimal("1739.95"),
                best_ask=Decimal("1740.00"),
                funding_rate_8h=Decimal("0.0010"),
            )
        )
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        res_create = client.post(
            "/api/v1/bots",
            json={
                "name": "ETH Safe Refresh Cost Floor Test",
                "symbol": "ETHUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "1740.00",
                "strategy_config": {
                    "strategy_mode": "RECORDED_POINT_GRID",
                    "exit_mode": "FIXED_LIMIT_BOOK",
                    "buy_dip_pct": "0.005",
                    "sell_profit_pct": "0.005",
                    "tp_mode": "STRICT_GROSS_PCT",
                    "order_size_mode": "CONTRACTS",
                    "order_size_value": "1",
                    "leverage": 1,
                    "grid_window_size": 5,
                },
            },
        )
        assert res_create.status_code == 200
        bot_doc = res_create.json()["bot"]
        bid = bot_doc["bot_id"]
        assert Decimal(bot_doc["active_buy_orders"][0]["target_price_usd"]) == Decimal("1731.30")

        # 1. Exchange executes B1 ($1731.30, 1 ct) WITHOUT orchestrator processing WS fill yet
        matched = adapter.update_market_quote(
            MarketQuote(
                symbol="ETHUSD",
                ltp=Decimal("1731.00"),
                mark_price=Decimal("1731.00"),
                best_bid=Decimal("1730.95"),
                best_ask=Decimal("1731.00"),
                funding_rate_8h=Decimal("0.0010"),
            )
        )
        assert len(matched) == 1
        assert Decimal(matched[0]["price"]) == Decimal("1731.30")
        assert adapter.positions[3136]["size"] == 3

        # 2. Price sits at $1723.00 when user clicks Refresh (B1 missed fill hasn't been synced yet)
        adapter.quotes["ETHUSD"] = MarketQuote(
            symbol="ETHUSD",
            ltp=Decimal("1723.00"),
            mark_price=Decimal("1723.00"),
            best_bid=Decimal("1722.95"),
            best_ask=Decimal("1723.00"),
            funding_rate_8h=Decimal("0.0010"),
        )

        res_ref = client.post(f"/api/v1/bots/{bid}/refresh-orders")
        assert res_ref.status_code == 200
        ref_body = res_ref.json()
        ref_bot = ref_body["bot"]

        # Missed buy fill MUST be settled first (total_buys_executed == 1, 3 held contracts) before resetting C = $1723.00
        assert ref_bot["stats_inr"]["total_buys_executed"] == 1
        assert ref_bot["stats_inr"]["open_contracts_total"] == 3
        assert ref_bot["exchange_net_position"]["net_contracts"] == 3
        assert Decimal(ref_body["new_center_usd"]) == Decimal("1723.00")
        assert Decimal(ref_bot["center_point_usd"]) == Decimal("1723.00")

        # Pre-refresh baseline is reset like opening a brand-new bot:
        # Fresh 5 Buys below $1723.00 (B1 = $1714.35) AND clean 3 Sells above $1723.00 (S1 = $1731.65, zero gap!)
        assert ref_body["placed_buys"] == 5
        assert ref_body["placed_sells"] == 3
        assert Decimal(ref_bot["active_buy_orders"][0]["target_price_usd"]) == Decimal("1714.35")
        sell_prices = [Decimal(s["target_price_usd"]) for s in ref_bot["active_sell_orders"]]
        assert sell_prices == [Decimal("1731.65"), Decimal("1740.35"), Decimal("1749.10")]

        # 3. Subsequent 15s reconciler pass causes ZERO churn (keeps exact same open order IDs)
        oids_after_refresh = {oid for oid, o in adapter.open_orders.items() if o.state == "open"}
        assert len(oids_after_refresh) == 8

        async def _run_reconcile_pass():
            b = await api_orch.repo.get_bot(bid)
            assert b is not None
            prod = api_orch.products["ETHUSD"]
            await reconcile_bot_with_exchange(b, api_orch.repo, adapter, prod, run_startup_catchup=False)

        asyncio.run(_run_reconcile_pass())
        oids_after_reconcile = {oid for oid, o in adapter.open_orders.items() if o.state == "open"}
        assert oids_after_reconcile == oids_after_refresh

        # 4. Option B protection still applies to NEW buys executed AFTER Refresh ($1714.35 post-refresh lot)
        from app.core.center_engine import build_desired_sell_slots
        from app.models.domain import PositionLot

        async def _check_post_refresh_option_b():
            b = await api_orch.repo.get_bot(bid)
            assert b is not None
            prod = api_orch.products["ETHUSD"]
            new_post_lot = PositionLot(
                lot_id="post_refresh_lot",
                bot_id=b.bot_id,
                sequence_no=99,
                environment=EnvironmentProfile.INDIA_MAINNET,
                symbol="ETHUSD",
                product_id=3136,
                contract_value=prod.contract_value,
                center_before_entry_usd=Decimal("1723.00"),
                entry_price_usd=Decimal("1714.35"),
                contracts=1,
                remaining_contracts=1,
                target_sell_price_usd=Decimal("1722.95"),
                is_adopted=False,
            )
            b_drop = b.model_copy()
            b_drop.center_point_usd = Decimal("1690.00")
            return build_desired_sell_slots(b_drop, sellable_contracts=1, product=prod, preserve_existing=False, open_lots=[new_post_lot])

        post_protected = asyncio.run(_check_post_refresh_option_b())
        assert post_protected[0].target_price_usd >= Decimal("1722.95")


def test_refresh_uses_live_mid_when_last_price_off_book_like_polusd(tmp_path, monkeypatch):
    import app.config as cfg_mod
    from app.models.domain import ProductSpec

    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        pol_spec = ProductSpec(
            product_id=99015,
            symbol="POLUSD",
            tick_size=Decimal("0.00001"),
            contract_value=Decimal("1"),
        )
        adapter.products[99015] = pol_spec
        api_orch.products["POLUSD"] = pol_spec
        adapter.positions[99015] = {"size": 20, "entry_price": Decimal("0.06280"), "margin_inr": Decimal("500")}
        # Simulate POLUSD stale last-trade print $0.06217 while live Bid/Ask/Mark sits at $0.06255-$0.06259 / $0.06257
        adapter.quotes["POLUSD"] = MarketQuote(
            symbol="POLUSD",
            ltp=Decimal("0.06217"),
            mark_price=Decimal("0.06257"),
            best_bid=Decimal("0.06255"),
            best_ask=Decimal("0.06259"),
            funding_rate_8h=Decimal("0.0001"),
        )
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        res_create = client.post(
            "/api/v1/bots",
            json={
                "name": "POL Live Book Center Test",
                "symbol": "POLUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "0.06300",
                "strategy_config": {
                    "strategy_mode": "RECORDED_POINT_GRID",
                    "exit_mode": "FIXED_LIMIT_BOOK",
                    "buy_dip_pct": "0.005",
                    "sell_profit_pct": "0.005",
                    "tp_mode": "STRICT_GROSS_PCT",
                    "order_size_mode": "CONTRACTS",
                    "order_size_value": "2",
                    "leverage": 1,
                    "grid_window_size": 5,
                },
            },
        )
        assert res_create.status_code == 200
        bid = res_create.json()["bot"]["bot_id"]

        res_ref = client.post(f"/api/v1/bots/{bid}/refresh-orders")
        assert res_ref.status_code == 200
        body = res_ref.json()
        assert Decimal(body["new_center_usd"]) == Decimal("0.06257")
        assert Decimal(body["bot"]["center_point_usd"]) == Decimal("0.06257")
        # B1 = floor(0.06257 * 0.995) = 0.06225; S1 = ceil(0.06257 * 1.005) = 0.06289 (zero gap around $0.06257)
        assert Decimal(body["bot"]["active_buy_orders"][0]["target_price_usd"]) == Decimal("0.06225")
        assert Decimal(body["bot"]["active_sell_orders"][0]["target_price_usd"]) == Decimal("0.06289")


def test_contract_value_change_halts_bot_with_notice_and_resumes_after_edit(tmp_path, monkeypatch):
    import asyncio
    import app.config as cfg_mod

    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("500000"))
        adapter.positions[27] = {"size": 20, "entry_price": Decimal("70000.0"), "margin_inr": Decimal("25000")}
        adapter.update_market_quote(
            MarketQuote(
                symbol="BTCUSD",
                ltp=Decimal("70000.0"),
                mark_price=Decimal("70000.0"),
                best_bid=Decimal("69995.0"),
                best_ask=Decimal("70000.0"),
                funding_rate_8h=Decimal("0.0001"),
            )
        )
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        res_create = client.post(
            "/api/v1/bots",
            json={
                "name": "BTC Contract Size Safeguard Test",
                "symbol": "BTCUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "70000.0",
                "strategy_config": {
                    "strategy_mode": "RECORDED_POINT_GRID",
                    "exit_mode": "FIXED_LIMIT_BOOK",
                    "buy_dip_pct": "0.005",
                    "sell_profit_pct": "0.005",
                    "tp_mode": "STRICT_GROSS_PCT",
                    "order_size_mode": "CONTRACTS",
                    "order_size_value": "10",
                    "leverage": 1,
                    "grid_window_size": 5,
                },
            },
        )
        assert res_create.status_code == 200
        bot_doc = res_create.json()["bot"]
        bid = bot_doc["bot_id"]
        assert Decimal(bot_doc["contract_value"]) == Decimal("0.001")
        assert len({oid for oid, o in adapter.open_orders.items() if o.state == "open"}) == 7  # 2 Sells (20 cts @ 10/rung) + 5 Buys

        # 1. Exchange changes 1 contract from 0.001 BTC -> 0.01 BTC (10x change)
        adapter.products[27].contract_value = Decimal("0.01")
        api_orch.products["BTCUSD"].contract_value = Decimal("0.01")

        async def _trigger_reconcile():
            b = await api_orch.repo.get_bot(bid)
            assert b is not None
            await api_orch._reconcile_one_bot(b, run_startup_catchup=False)

        asyncio.run(_trigger_reconcile())

        # Bot MUST be halted with CONTRACT_SIZE_HALTED, clear Notice reason, and ALL open Buy & Sell orders cancelled
        res_get = client.get(f"/api/v1/bots/{bid}")
        assert res_get.status_code == 200
        halted = res_get.json()["bot"]
        assert halted["status"] == "CONTRACT_SIZE_HALTED"
        assert "CONTRACT_SIZE_CHANGED" in (halted["last_safeguard_reason"] or "")
        assert "0.001" in halted["last_safeguard_reason"] and "0.01" in halted["last_safeguard_reason"]
        assert len([o for o in adapter.open_orders.values() if o.state == "open"]) == 0
        # Position itself was NOT market-closed
        assert adapter.positions[27]["size"] == 20

        # Refresh & Pause must NOT clear or overwrite CONTRACT_SIZE_HALTED
        assert client.post(f"/api/v1/bots/{bid}/refresh-orders").status_code == 409
        res_pause = client.post(f"/api/v1/bots/{bid}/pause")
        assert res_pause.json()["bot"]["status"] == "CONTRACT_SIZE_HALTED"

        # 2. Client adjusts lot quantity (10 -> 1) in Edit Live Rules & Apply -> restarts cleanly at new contract_value
        res_adj = client.post(
            f"/api/v1/bots/{bid}/adjust-params",
            json={"order_size_value": "1"},
        )
        assert res_adj.status_code == 200
        restarted = res_adj.json()["bot"]
        assert restarted["status"] == "HOLDING_ACTIVE"
        assert restarted["last_safeguard_reason"] is None
        assert Decimal(restarted["contract_value"]) == Decimal("0.01")
        assert restarted["strategy_config"]["order_size_value"] == "1"
        assert len([o for o in adapter.open_orders.values() if o.state == "open"]) == 10

        # 3. Simulate a second contract change (0.01 -> 0.005) & acknowledge via /resume
        adapter.products[27].contract_value = Decimal("0.005")
        api_orch.products["BTCUSD"].contract_value = Decimal("0.005")
        asyncio.run(_trigger_reconcile())
        assert client.get(f"/api/v1/bots/{bid}").json()["bot"]["status"] == "CONTRACT_SIZE_HALTED"
        res_res = client.post(f"/api/v1/bots/{bid}/resume")
        assert res_res.status_code == 200
        resumed = res_res.json()["bot"]
        assert resumed["status"] == "HOLDING_ACTIVE"
        assert Decimal(resumed["contract_value"]) == Decimal("0.005")
        assert resumed["last_safeguard_reason"] is None


def test_account_overview_reports_24h_and_overall_realized_pnl(tmp_path, monkeypatch):
    import asyncio
    from datetime import timedelta
    import app.config as cfg_mod

    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        api_orch = app.state.orchestrator
        adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("300000"))
        adapter.update_market_quote(
            MarketQuote(
                symbol="ETHUSD",
                ltp=Decimal("1710.00"),
                mark_price=Decimal("1710.00"),
                best_bid=Decimal("1709.95"),
                best_ask=Decimal("1710.00"),
                funding_rate_8h=Decimal("0.0001"),
            )
        )
        api_orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

        res_create = client.post(
            "/api/v1/bots",
            json={
                "name": "ETH 24h PnL Summary Test",
                "symbol": "ETHUSD",
                "environment": "INDIA_MAINNET",
                "ltp_source": "MANUAL_START_LTP",
                "manual_start_ltp_usd": "1710.00",
                "strategy_config": {
                    "strategy_mode": "RECORDED_POINT_GRID",
                    "exit_mode": "FIXED_LIMIT_BOOK",
                    "buy_dip_pct": "0.005",
                    "sell_profit_pct": "0.005",
                    "tp_mode": "STRICT_GROSS_PCT",
                    "order_size_mode": "CONTRACTS",
                    "order_size_value": "1",
                    "leverage": 1,
                    "grid_window_size": 5,
                },
            },
        )
        assert res_create.status_code == 200
        bid = res_create.json()["bot"]["bot_id"]

        async def _seed_pnl_events():
            now = datetime.now(timezone.utc)
            b = await api_orch.repo.get_bot(bid)
            assert b is not None
            b.stats_inr.net_realized_pnl_inr = Decimal("4870.95")
            await api_orch.repo.save_bot(b)
            # Older close (26h ago -> counts in Overall, NOT in 24h)
            await api_orch.repo.add_pnl_entry(
                {
                    "event_id": "pnl_old",
                    "bot_id": bid,
                    "environment": "INDIA_MAINNET",
                    "symbol": "ETHUSD",
                    "net_amount_inr": Decimal("4000.00"),
                    "recorded_at": now - timedelta(hours=26),
                }
            )
            # Two closes inside trailing 24h window (+920.50 - 49.55 = +870.95)
            await api_orch.repo.add_pnl_entry(
                {
                    "event_id": "pnl_24h_1",
                    "bot_id": bid,
                    "environment": "INDIA_MAINNET",
                    "symbol": "ETHUSD",
                    "net_amount_inr": Decimal("920.50"),
                    "recorded_at": now - timedelta(hours=4),
                }
            )
            await api_orch.repo.add_pnl_entry(
                {
                    "event_id": "pnl_24h_2",
                    "bot_id": bid,
                    "environment": "INDIA_MAINNET",
                    "symbol": "ETHUSD",
                    "net_amount_inr": Decimal("-49.55"),
                    "recorded_at": now - timedelta(minutes=15),
                }
            )

        asyncio.run(_seed_pnl_events())
        res_ov = client.get("/api/v1/account/overview?refresh=true")
        assert res_ov.status_code == 200
        ov = res_ov.json()
        assert Decimal(ov["overall_realized_pnl_inr"]) == Decimal("4870.95")
        assert Decimal(ov["realized_24h_pnl_inr"]) == Decimal("870.95")
        assert ov["realized_24h_trades_count"] == 2


def test_multi_user_invite_registration_login_and_admin_controls(tmp_path, monkeypatch):
    import app.config as cfg_mod
    from starlette.websockets import WebSocketDisconnect

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "REDIS_URL=redis://127.0.0.1:6379/0",
                "REGISTRATION_INVITE_CODE=INVITE_991",
                "INITIAL_ADMIN_EMAIL=boss@bot1.local",
                "INITIAL_ADMIN_PASSWORD=admin_pass_123",
                "INITIAL_ADMIN_NAME=MasterAdmin",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")
    monkeypatch.setattr(cfg_mod.settings, "registration_invite_code", "")
    monkeypatch.setattr(cfg_mod.settings, "initial_admin_email", "admin@bot1.local")
    monkeypatch.setattr(cfg_mod.settings, "initial_admin_password", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        # Unauthenticated /health stays locked without leaking secrets; private APIs return 401
        h_locked = client.get("/api/v1/health")
        assert h_locked.status_code == 200
        assert h_locked.json()["auth_required"] is True
        assert h_locked.json()["locked"] is True
        assert h_locked.json()["invite_required"] is True
        assert client.get("/api/v1/bots").status_code == 401
        assert client.get("/api/v1/account/overview").status_code == 401

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/stream"):
                pass

        # Registration requires exact invite code
        bad_reg = client.post(
            "/api/v1/auth/register",
            json={
                "email": "alice@bot1.local",
                "password": "alice_secret_pw",
                "display_name": "Alice",
                "invite_code": "WRONG_CODE",
            },
        )
        assert bad_reg.status_code == 403

        good_reg = client.post(
            "/api/v1/auth/register",
            json={
                "email": "Alice@Bot1.Local",
                "password": "alice_secret_pw",
                "display_name": "Alice Trader",
                "invite_code": "INVITE_991",
            },
        )
        assert good_reg.status_code == 200
        reg_body = good_reg.json()
        alice_tok = reg_body["token"]
        assert alice_tok.startswith("b1u.")
        assert reg_body["user"]["role"] == "user"
        assert reg_body["user"]["email"] == "alice@bot1.local"
        assert reg_body["has_credentials"] is False

        # Duplicate email rejected cleanly
        dup_reg = client.post(
            "/api/v1/auth/register",
            json={
                "email": "alice@bot1.local",
                "password": "alice_secret_pw",
                "invite_code": "INVITE_991",
            },
        )
        assert dup_reg.status_code == 409

        # Normal user cannot access Admin invite/user endpoints
        alice_hdr = {"Authorization": f"Bearer {alice_tok}"}
        assert client.get("/api/v1/auth/admin/invite-code", headers=alice_hdr).status_code == 403
        assert client.get("/api/v1/system/audit-logs", headers=alice_hdr).status_code == 403

        # Admin logs in with INITIAL_ADMIN_EMAIL/PASSWORD and rotates invite code
        admin_login = client.post(
            "/api/v1/auth/login",
            json={"email": "boss@bot1.local", "password": "admin_pass_123"},
        )
        assert admin_login.status_code == 200
        admin_tok = admin_login.json()["token"]
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
        assert admin_login.json()["user"]["role"] == "admin"

        inv_get = client.get("/api/v1/auth/admin/invite-code", headers=admin_hdr)
        assert inv_get.status_code == 200
        assert inv_get.json()["invite_code"] == "INVITE_991"

        inv_put = client.put(
            "/api/v1/auth/admin/invite-code",
            headers=admin_hdr,
            json={"invite_code": "ROTATED_777"},
        )
        assert inv_put.status_code == 200

        # Old invite fails, rotated invite works
        assert (
            client.post(
                "/api/v1/auth/register",
                json={"email": "bob@bot1.local", "password": "bob_secret_pw", "invite_code": "INVITE_991"},
            ).status_code
            == 403
        )
        bob_reg = client.post(
            "/api/v1/auth/register",
            json={"email": "bob@bot1.local", "password": "bob_secret_pw", "invite_code": "ROTATED_777"},
        )
        assert bob_reg.status_code == 200

        # Admin disables Alice -> Alice immediately receives 401 on existing token
        alice_id = reg_body["user"]["user_id"]
        dis_res = client.put(
            f"/api/v1/auth/admin/users/{alice_id}/status",
            headers=admin_hdr,
            json={"disabled": True},
        )
        assert dis_res.status_code == 200
        assert client.get("/api/v1/auth/me", headers=alice_hdr).status_code == 401


def test_multi_user_complete_isolation_wallets_bots_orders_fills_and_csv(tmp_path, monkeypatch):
    import asyncio
    import app.config as cfg_mod

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "REDIS_URL=redis://127.0.0.1:6379/0",
                "REGISTRATION_INVITE_CODE=ALPHA_INV",
                "INITIAL_ADMIN_PASSWORD=admin_master_pw",
                "DELTA_INDIA_API_KEY=admin_only_key",
                "DELTA_INDIA_API_SECRET=admin_only_secret",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "")
    monkeypatch.setattr(cfg_mod.settings, "delta_india_api_key", "")
    monkeypatch.setattr(cfg_mod.settings, "delta_india_api_secret", "")

    async def noop_connect(self):
        self.connected = False

    async def noop_ws_start(self):
        return None

    async def fake_products(self):
        return []

    monkeypatch.setattr(RedisManager, "connect", noop_connect)
    monkeypatch.setattr("app.adapters.delta_ws.DeltaWebSocketManager.start", noop_ws_start)
    monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_products", fake_products)

    with TestClient(app) as client:
        orch = app.state.orchestrator
        alice_reg = client.post(
            "/api/v1/auth/register",
            json={"email": "alice@bot1.local", "password": "pw_alice_1", "invite_code": "ALPHA_INV"},
        ).json()
        bob_reg = client.post(
            "/api/v1/auth/register",
            json={"email": "bob@bot1.local", "password": "pw_bob_123", "invite_code": "ALPHA_INV"},
        ).json()

        alice_uid = alice_reg["user"]["user_id"]
        bob_uid = bob_reg["user"]["user_id"]
        alice_hdr = {"Authorization": f"Bearer {alice_reg['token']}"}
        bob_hdr = {"Authorization": f"Bearer {bob_reg['token']}"}

        # Each user saves their own Delta Exchange API credentials without touching Admin .env
        async def fake_profile(self):
            return {"id": 1001, "email": "alice@bot1.local"}

        async def fake_wallet(self):
            return Decimal("150000"), Decimal("150000")

        monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_profile", fake_profile)
        monkeypatch.setattr("app.adapters.delta_rest.DeltaRestAdapter.get_wallet_balance_inr", fake_wallet)

        test_conn_res = client.post(
            "/api/v1/settings/test-connection?environment=INDIA_MAINNET",
            headers=alice_hdr,
            json={"environment": "INDIA_MAINNET", "api_key": "alice_delta_key", "api_secret": "alice_delta_sec"},
        )
        assert test_conn_res.status_code == 200
        assert test_conn_res.json()["connected"] is True

        c_a = client.put(
            "/api/v1/settings/credentials",
            headers=alice_hdr,
            json={"environment": "INDIA_MAINNET", "api_key": "alice_delta_key", "api_secret": "alice_delta_sec"},
        )
        c_b = client.put(
            "/api/v1/settings/credentials",
            headers=bob_hdr,
            json={"environment": "INDIA_MAINNET", "api_key": "bob_delta_key", "api_secret": "bob_delta_sec"},
        )
        assert c_a.status_code == 200 and c_b.status_code == 200
        assert "alice_delta_key" not in env_file.read_text(encoding="utf-8")
        assert "admin_only_key" in env_file.read_text(encoding="utf-8")

        assert client.get("/api/v1/settings/credentials", headers=alice_hdr).json()["profiles"][0]["api_key_masked"] == "ali...key"
        assert client.get("/api/v1/settings/credentials", headers=bob_hdr).json()["profiles"][0]["api_key_masked"] == "bob...key"

        # Inject two isolated fake exchanges (different balances & order books)
        alice_adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("150000"))
        bob_adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("420000"))
        eth_quote = MarketQuote(
            symbol="ETHUSD",
            ltp=Decimal("1710.00"),
            mark_price=Decimal("1710.00"),
            best_bid=Decimal("1709.95"),
            best_ask=Decimal("1710.00"),
            funding_rate_8h=Decimal("0.0001"),
        )
        alice_adapter.update_market_quote(eth_quote)
        bob_adapter.update_market_quote(eth_quote)
        orch.user_rest_adapters[alice_uid] = alice_adapter
        orch.user_rest_adapters[bob_uid] = bob_adapter

        # Both Alice and Bob create ETHUSD bots without interfering
        bot_payload = {
            "name": "ETH Multi-User Grid",
            "symbol": "ETHUSD",
            "environment": "INDIA_MAINNET",
            "ltp_source": "MANUAL_START_LTP",
            "manual_start_ltp_usd": "1710.00",
            "strategy_config": {
                "strategy_mode": "RECORDED_POINT_GRID",
                "exit_mode": "FIXED_LIMIT_BOOK",
                "buy_dip_pct": "0.005",
                "sell_profit_pct": "0.005",
                "tp_mode": "STRICT_GROSS_PCT",
                "order_size_mode": "CONTRACTS",
                "order_size_value": "1",
                "leverage": 1,
                "grid_window_size": 3,
            },
        }
        a_bot_res = client.post("/api/v1/bots", headers=alice_hdr, json=bot_payload)
        b_bot_res = client.post("/api/v1/bots", headers=bob_hdr, json=bot_payload)
        assert a_bot_res.status_code == 200 and b_bot_res.status_code == 200
        a_bid = a_bot_res.json()["bot"]["bot_id"]
        b_bid = b_bot_res.json()["bot"]["bot_id"]
        assert a_bid != b_bid

        # Strict bot list & wallet overview isolation
        a_bots = client.get("/api/v1/bots", headers=alice_hdr).json()["bots"]
        b_bots = client.get("/api/v1/bots", headers=bob_hdr).json()["bots"]
        assert [b["bot_id"] for b in a_bots] == [a_bid]
        assert [b["bot_id"] for b in b_bots] == [b_bid]

        a_ov = client.get("/api/v1/account/overview?refresh=true", headers=alice_hdr).json()
        b_ov = client.get("/api/v1/account/overview?refresh=true", headers=bob_hdr).json()
        assert Decimal(a_ov["wallet"]["total_inr"]) == Decimal("150000")
        assert Decimal(b_ov["wallet"]["total_inr"]) == Decimal("420000")

        # Cross-tenant route isolation: Alice cannot inspect/pause/stop/delete/export Bob's bot
        assert client.get(f"/api/v1/bots/{b_bid}", headers=alice_hdr).status_code == 404
        assert client.post(f"/api/v1/bots/{b_bid}/pause", headers=alice_hdr).status_code == 404
        assert client.delete(f"/api/v1/bots/{b_bid}", headers=alice_hdr).status_code == 404
        assert client.get(f"/api/v1/trades/history?bot_id={b_bid}", headers=alice_hdr).status_code == 404

        # Seed realized PnL strictly on Alice + verify per-user UI WS broadcast isolation
        async def _verify_pnl_and_ws():
            q_a: asyncio.Queue = asyncio.Queue(maxsize=10)
            q_b: asyncio.Queue = asyncio.Queue(maxsize=10)
            orch.ui_subscribers.add(q_a)
            orch.ui_subscribers.add(q_b)
            orch.ui_subscriber_users[q_a] = alice_uid
            orch.ui_subscriber_users[q_b] = bob_uid
            await orch.broadcast({"event": "bot_status_changed", "data": {"bot_id": a_bid}}, user_id=alice_uid)
            assert q_a.qsize() == 1
            assert q_b.qsize() == 0

            ab = await orch.repo.get_bot(a_bid, user_id=alice_uid)
            assert ab is not None
            ab.stats_inr.net_realized_pnl_inr = Decimal("312.40")
            await orch.repo.save_bot(ab)
            await orch.repo.add_pnl_entry(
                {
                    "event_id": "pnl_alice_only",
                    "user_id": alice_uid,
                    "bot_id": a_bid,
                    "environment": "INDIA_MAINNET",
                    "symbol": "ETHUSD",
                    "net_amount_inr": Decimal("312.40"),
                    "recorded_at": datetime.now(timezone.utc),
                }
            )

        asyncio.run(_verify_pnl_and_ws())

        a_ov2 = client.get("/api/v1/account/overview?refresh=true", headers=alice_hdr).json()
        b_ov2 = client.get("/api/v1/account/overview?refresh=true", headers=bob_hdr).json()
        assert Decimal(a_ov2["realized_24h_pnl_inr"]) == Decimal("312.40")
        assert Decimal(b_ov2["realized_24h_pnl_inr"]) == Decimal("0.00")


@pytest.mark.asyncio
async def test_legacy_single_tenant_redis_migrates_idempotently_to_admin(tmp_path, monkeypatch):
    import app.config as cfg_mod
    from app.core.orchestrator import BotOrchestrator
    from app.db.repositories import TradingRepository
    from app.models.domain import DEFAULT_ADMIN_USER_ID, LotStatus, PositionLot

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "DASHBOARD_AUTH_TOKEN=legacy_tok_77",
                "DELTA_INDIA_API_KEY=legacy_env_key",
                "DELTA_INDIA_API_SECRET=legacy_env_sec",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "ENV_FILE_PATH", env_file)
    monkeypatch.setattr(cfg_mod.settings, "dashboard_auth_token", "legacy_tok_77")
    monkeypatch.setattr(cfg_mod.settings, "initial_admin_password", "")

    class FakeLegacyRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}
            self.hashes: dict[str, dict[str, str]] = {}
            self.lists: dict[str, list[str]] = {}

        async def ping(self):
            return True

        async def get(self, k: str):
            return self.kv.get(k)

        async def set(self, k: str, v: str, nx: bool = False, ex: int | None = None):
            if nx and k in self.kv:
                return None
            self.kv[k] = v
            return True

        async def expire(self, k: str, ttl: int):
            return True

        async def delete(self, *keys: str):
            for k in keys:
                self.kv.pop(k, None)
                self.hashes.pop(k, None)
                self.lists.pop(k, None)
            return len(keys)

        async def hset(self, k: str, field: str | None = None, value: str | None = None, mapping: dict[str, str] | None = None):
            h = self.hashes.setdefault(k, {})
            if mapping:
                h.update(mapping)
            elif field is not None and value is not None:
                h[field] = value
            return 1

        async def hget(self, k: str, field: str):
            return self.hashes.get(k, {}).get(field)

        async def hgetall(self, k: str):
            return dict(self.hashes.get(k, {}))

        async def hdel(self, k: str, field: str):
            return 1 if self.hashes.get(k, {}).pop(field, None) is not None else 0

        async def hlen(self, k: str):
            return len(self.hashes.get(k, {}))

        async def llen(self, k: str):
            return len(self.lists.get(k, []))

        async def lpush(self, k: str, *vals: str):
            lst = self.lists.setdefault(k, [])
            for v in vals:
                lst.insert(0, v)
            return len(lst)

        async def rpush(self, k: str, *vals: str):
            lst = self.lists.setdefault(k, [])
            lst.extend(vals)
            return len(lst)

        async def lrange(self, k: str, start: int, end: int):
            lst = self.lists.get(k, [])
            return lst[start : (None if end == -1 else end + 1)]

        async def ltrim(self, k: str, start: int, end: int):
            if k in self.lists:
                self.lists[k] = self.lists[k][start : end + 1]
            return True

        async def aclose(self):
            return None

    rm = RedisManager(url="redis://127.0.0.1:6379/0", prefix="bot1")
    fake_redis = FakeLegacyRedis()
    rm.client = fake_redis  # type: ignore[assignment]
    rm.connected = True
    repo = TradingRepository(redis=rm)

    # Seed old single-tenant Redis schema
    legacy_bot = BotDocument(
        bot_id="bot_legacy_btc",
        name="Live Legacy BTC",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        initial_start_ltp_usd=Decimal("70000"),
        center_point_usd=Decimal("70000"),
    )
    legacy_lot = PositionLot(
        lot_id="lot_legacy_1",
        bot_id="bot_legacy_btc",
        sequence_no=1,
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="BTCUSD",
        product_id=27,
        contract_value=Decimal("0.001"),
        center_before_entry_usd=Decimal("70000"),
        entry_price_usd=Decimal("69650"),
        contracts=2,
        remaining_contracts=2,
        target_sell_price_usd=Decimal("70000"),
        status=LotStatus.OPEN_ACTIVE,
    )
    from app.db.repositories import dumps_json, serialize_for_store

    await fake_redis.hset("bot1:bots", "bot_legacy_btc", dumps_json(serialize_for_store(legacy_bot.model_dump())))
    await fake_redis.hset("bot1:lots:bot_legacy_btc", "lot_legacy_1", dumps_json(serialize_for_store(legacy_lot.model_dump())))
    await fake_redis.lpush(
        "bot1:pnl_ledger",
        dumps_json({"event_id": "pnl_old_1", "bot_id": "bot_legacy_btc", "environment": "INDIA_MAINNET", "symbol": "BTCUSD", "net_amount_inr": "512.50", "recorded_at": datetime.now(timezone.utc).isoformat()}),
    )

    orch = BotOrchestrator(redis=rm, repo=repo)
    await orch._bootstrap_admin_and_migrate()

    # Migrated cleanly under Admin, and second migration run is a no-op
    assert await repo.migrate_legacy_to_admin(DEFAULT_ADMIN_USER_ID) is False
    admin_user = await repo.get_user(DEFAULT_ADMIN_USER_ID)
    assert admin_user is not None and admin_user.role == "admin"

    migrated_bots = await repo.list_bots(user_id=DEFAULT_ADMIN_USER_ID)
    assert [b.bot_id for b in migrated_bots] == ["bot_legacy_btc"]
    migrated_lots = await repo.list_lots("bot_legacy_btc", only_open=True, user_id=DEFAULT_ADMIN_USER_ID)
    assert [l.lot_id for l in migrated_lots] == ["lot_legacy_1"]
    migrated_pnl = await repo.list_pnl_entries(user_id=DEFAULT_ADMIN_USER_ID)
    assert len(migrated_pnl) == 1 and migrated_pnl[0]["net_amount_inr"] == "512.50"
    api_key, api_secret, _ = await orch._resolve_live_credentials(DEFAULT_ADMIN_USER_ID)
    assert api_key == "legacy_env_key" and api_secret == "legacy_env_sec"


@pytest.mark.asyncio
async def test_no_taker_buy_or_sell_loop_and_maker_fill_never_replaces_same_price():
    """
    Production regression suite for all three observed live loops:
    1) XAUTUSD Taker Sell loop (`KeyError: 'needs_reconcile'` when real Delta POST /v2/orders returns state='closed' with no immediate_fill).
    2) XAUTUSD / MONUSD Taker Buy loop (crossing buy fills immediately, reconciler drops fill missing client_order_id).
    3) MONUSD Maker->Taker same-price bug (resting Maker fills before WS arrives, next tick must reconcile first instead of re-placing at same price).
    4) Idle ticks with open S1..S5 & B1..B5 must NOT spam get_open_orders / sync_sliding_grid_with_exchange.
    """
    from app.core.grid_sync import clear_crossing_guard

    class RealDeltaLikeAdapter(FakeDeltaExchangeAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.buy_submits = 0
            self.sell_submits = 0
            self.open_order_polls = 0

        async def get_open_orders(self, product_id=None):
            self.open_order_polls += 1
            return await super().get_open_orders(product_id=product_id)

        async def place_order(self, product_id, size, side, limit_price, client_order_id, post_only=False, reduce_only=False, order_type="limit_order"):
            if side == "buy":
                self.buy_submits += 1
            else:
                self.sell_submits += 1
            raw = await super().place_order(
                product_id, size, side, limit_price, client_order_id, post_only=post_only, reduce_only=reduce_only, order_type=order_type
            )
            imm = raw.pop("immediate_fill", None)
            if imm is not None:
                raw["state"] = "closed"
                raw["unfilled_size"] = 0
                raw["average_fill_price"] = imm["price"]
                # Match real Delta /v2/fills: strip client_order_id
                for f in self.fills:
                    if f.get("fill_id") == imm.get("fill_id"):
                        f.pop("client_order_id", None)
                        f["id"] = f["fill_id"]
            else:
                raw["unfilled_size"] = size
            return raw

    # --- 1. XAUTUSD Taker BUY crash -> exactly 1 buy, C moves immediately, zero loop across 10 ticks ---
    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    orch = BotOrchestrator(redis=redis, repo=repo)
    orch.has_leader_lock = True

    adapter = RealDeltaLikeAdapter(initial_wallet_inr=Decimal("536000"))
    xaut = ProductSpec(product_id=99002, symbol="XAUTUSD", tick_size=Decimal("0.01"), contract_value=Decimal("0.001"))
    adapter.products[99002] = xaut
    orch.products["XAUTUSD"] = xaut
    orch.rest_adapters[EnvironmentProfile.INDIA_MAINNET] = adapter

    bot_x = BotDocument(
        bot_id="bot_xaut_buy_sell_loop",
        name="XAUT Loop Guard Test",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="XAUTUSD",
        product_id=99002,
        contract_value=Decimal("0.001"),
        status=BotStatus.ARMED_FLAT,
        initial_start_ltp_usd=Decimal("3780.97"),
        center_point_usd=Decimal("3780.97"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            exit_mode="FIXED_LIMIT_BOOK",
            buy_dip_pct=Decimal("0.001"),
            sell_profit_pct=Decimal("0.001"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_mode="CONTRACTS",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    clear_crossing_guard(bot_x.bot_id)
    await repo.save_bot(bot_x)

    q_crash = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3773.10"), mark_price=Decimal("3773.10"), best_bid=Decimal("3773.05"), best_ask=Decimal("3773.10"))
    adapter.quotes["XAUTUSD"] = q_crash
    for _ in range(10):
        await orch.handle_market_quote(q_crash)

    bx = await repo.get_bot(bot_x.bot_id)
    assert bx is not None
    assert bx.stats_inr.total_buys_executed == 1
    assert bx.center_point_usd == Decimal("3773.10")
    assert adapter.positions[99002]["size"] == 1
    assert bx.next_buy_price_usd == Decimal("3769.32")

    # Idle ticks while resting 1S & 5B are open and price sits inside (B1, S1) must make ZERO get_open_orders calls!
    polls_before_idle = adapter.open_order_polls
    q_idle = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3774.00"), mark_price=Decimal("3774.00"), best_bid=Decimal("3773.95"), best_ask=Decimal("3774.05"))
    adapter.quotes["XAUTUSD"] = q_idle
    for _ in range(5):
        await orch.handle_market_quote(q_idle)
    assert adapter.open_order_polls == polls_before_idle

    # --- 2. XAUTUSD Taker SELL jump -> no KeyError, exactly 1 sell, C moves immediately, zero loop across 10 ticks ---
    # Seed 10 held contracts @ $3,760 so S1 sits cleanly at $3,765.77 (+0.1% above C=$3,762.00) and multiple sells COULD happen if it looped
    bx = await repo.get_bot(bot_x.bot_id)
    assert bx is not None
    adapter.positions[99002]["size"] = 10
    adapter.positions[99002]["entry_price"] = Decimal("3760.00")
    await reconcile_bot_with_exchange(bx, repo, adapter, xaut, run_startup_catchup=False, place_orders=False)
    bx = await repo.get_bot(bot_x.bot_id)
    assert bx is not None
    bx.center_point_usd = Decimal("3762.00")
    bx.active_sell_orders = []
    await repo.save_bot(bx)
    clear_crossing_guard(bot_x.bot_id)

    q_jump = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3766.50"), mark_price=Decimal("3766.50"), best_bid=Decimal("3766.50"), best_ask=Decimal("3766.55"))
    adapter.quotes["XAUTUSD"] = q_jump
    for _ in range(10):
        await orch.handle_market_quote(q_jump)

    bx_sold = await repo.get_bot(bot_x.bot_id)
    assert bx_sold is not None
    assert bx_sold.stats_inr.total_sells_completed == 1
    assert bx_sold.center_point_usd == Decimal("3766.50")
    assert adapter.positions[99002]["size"] == 9  # Exactly 1 sold, NOT 10!

    # --- 3. MONUSD Maker fill -> next tick (without WS!) reconciles FIRST & moves C, NEVER re-places Taker @ 0.00735 ---
    mon = ProductSpec(product_id=99003, symbol="MONUSD", tick_size=Decimal("0.00001"), contract_value=Decimal("100"))
    adapter.products[99003] = mon
    orch.products["MONUSD"] = mon
    bot_m = BotDocument(
        bot_id="bot_mon_maker_no_dup",
        name="MON Live Grid Bot",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="MONUSD",
        product_id=99003,
        contract_value=Decimal("100"),
        status=BotStatus.ARMED_FLAT,
        initial_start_ltp_usd=Decimal("0.00740"),
        center_point_usd=Decimal("0.00740"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            exit_mode="FIXED_LIMIT_BOOK",
            buy_dip_pct=Decimal("0.006"),
            sell_profit_pct=Decimal("0.006"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_mode="CONTRACTS",
            order_size_value=Decimal("2"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    clear_crossing_guard(bot_m.bot_id)
    await repo.save_bot(bot_m)

    q_mon_hi = MarketQuote(symbol="MONUSD", ltp=Decimal("0.00740"), mark_price=Decimal("0.00740"), best_bid=Decimal("0.00739"), best_ask=Decimal("0.00740"))
    adapter.quotes["MONUSD"] = q_mon_hi
    await orch.handle_market_quote(q_mon_hi)
    bm = await repo.get_bot(bot_m.bot_id)
    assert bm is not None and len(bm.active_buy_orders) == 5
    b1_px = bm.active_buy_orders[0].target_price_usd  # 0.00735

    # Resting Maker B1 fills on Delta WITHOUT WS user_trades notifying orchestrator!
    q_mon_hit = MarketQuote(symbol="MONUSD", ltp=b1_px, mark_price=b1_px, best_bid=b1_px - Decimal("0.00001"), best_ask=b1_px)
    matched_maker = adapter.update_market_quote(q_mon_hit)
    assert len(matched_maker) == 1
    # Strip client_order_id from fill just like real Delta /v2/fills
    for f in adapter.fills:
        if f.get("fill_id") == matched_maker[0]["fill_id"]:
            f.pop("client_order_id", None)
            f["id"] = f["fill_id"]

    buys_before_tick = adapter.buy_submits
    # Next market tick arrives at the exact same price b1_px -> MUST reconcile first & shift C, NOT re-place a Taker buy at b1_px!
    await orch.handle_market_quote(q_mon_hit)
    bm_after = await repo.get_bot(bot_m.bot_id)
    assert bm_after is not None
    assert bm_after.stats_inr.total_buys_executed == 1
    assert bm_after.center_point_usd == b1_px
    assert adapter.positions[99003]["size"] == 2  # Still 2 contracts (ONLY the 1 Maker fill, ZERO duplicate Taker buy!)
    assert bm_after.next_buy_price_usd < b1_px
    clear_crossing_guard(bot_x.bot_id)
    clear_crossing_guard(bot_m.bot_id)


@pytest.mark.asyncio
async def test_anti_loop_guards_both_sides_multi_x_sweep_and_private_ws_auth_order():
    """
    Verify:
    1) Duplicate crossing guard blocks both Buy and Sell retries for the same (C, target_px).
    2) Multi-x 4-rung resting sweep filling in the same timestamp updates C to the furthest filled rung (B4).
    3) DeltaWebSocketManager sends subscribe ONLY after key-auth succeeds and detects channel-level auth errors.
    """
    import json
    from app.adapters.delta_ws import DeltaWebSocketManager
    from app.core.grid_sync import clear_crossing_guard, sync_sliding_grid_with_exchange
    from app.models.domain import GridOrderSlot, OrderRecord, OrderSide

    redis = RedisManager(url="")
    repo = TradingRepository(redis=redis)
    xaut = ProductSpec(product_id=99002, symbol="XAUTUSD", tick_size=Decimal("0.01"), contract_value=Decimal("0.001"))

    class ImmediateClosedAdapter(FakeDeltaExchangeAdapter):
        def __init__(self):
            super().__init__(initial_wallet_inr=Decimal("500000"))
            self.products[99002] = xaut
            self.buy_calls = 0
            self.sell_calls = 0

        async def place_order(self, product_id, size, side, limit_price, client_order_id, post_only=False, reduce_only=False, order_type="limit_order"):
            if side == "buy":
                self.buy_calls += 1
            else:
                self.sell_calls += 1
            raw = await super().place_order(
                product_id, size, side, limit_price, client_order_id, post_only=post_only, reduce_only=reduce_only, order_type=order_type
            )
            imm = raw.pop("immediate_fill", None)
            if imm is not None:
                raw["state"] = "closed"
                raw["unfilled_size"] = 0
                raw["average_fill_price"] = imm["price"]
                for f in self.fills:
                    if f.get("fill_id") == imm.get("fill_id"):
                        f.pop("client_order_id", None)
                        f["id"] = f["fill_id"]
            return raw

    adapter = ImmediateClosedAdapter()
    q_crash = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3773.10"), mark_price=Decimal("3773.10"), best_bid=Decimal("3773.05"), best_ask=Decimal("3773.10"))
    adapter.quotes["XAUTUSD"] = q_crash

    bot = BotDocument(
        bot_id="bot_dual_guard",
        name="Dual Guard Bot",
        environment=EnvironmentProfile.INDIA_MAINNET,
        symbol="XAUTUSD",
        product_id=99002,
        contract_value=Decimal("0.001"),
        status=BotStatus.ARMED_FLAT,
        initial_start_ltp_usd=Decimal("3780.97"),
        center_point_usd=Decimal("3780.97"),
        strategy_config=StrategyConfig(
            strategy_mode="RECORDED_POINT_GRID",
            exit_mode="FIXED_LIMIT_BOOK",
            buy_dip_pct=Decimal("0.001"),
            sell_profit_pct=Decimal("0.001"),
            tp_mode="STRICT_GROSS_PCT",
            order_size_mode="CONTRACTS",
            order_size_value=Decimal("1"),
            leverage=1,
            grid_window_size=5,
        ),
    )
    clear_crossing_guard(bot.bot_id)
    await repo.save_bot(bot)
    now = datetime.now(timezone.utc)

    # 1a. Duplicate crossing BUY blocked when C hasn't moved
    await sync_sliding_grid_with_exchange(
        bot=bot, open_lots=[], repo=repo, adapter=adapter, product=xaut, quote=q_crash, book=None,
        exchange_open_orders=[], exch_long_qty=0, wallet_avail_inr=Decimal("500000"), now=now,
        allow_buys=True, immediate_fill_cb=None,
    )
    await sync_sliding_grid_with_exchange(
        bot=bot, open_lots=[], repo=repo, adapter=adapter, product=xaut, quote=q_crash, book=None,
        exchange_open_orders=[], exch_long_qty=1, wallet_avail_inr=Decimal("500000"), now=now,
        allow_buys=True, immediate_fill_cb=None,
    )
    assert adapter.buy_calls == 1
    assert "DUPLICATE_CROSSING_BUY_BLOCKED" in (bot.last_safeguard_reason or "")

    # 1b. Duplicate crossing SELL blocked when C hasn't moved (and returns needs_reconcile without KeyError!)
    adapter.sell_calls = 0
    adapter.positions[99002] = {"size": 5, "entry_price": Decimal("3760.00"), "margin_inr": Decimal("1600")}
    bot.center_point_usd = Decimal("3762.00")
    bot.active_sell_orders = []
    q_up = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3766.50"), mark_price=Decimal("3766.50"), best_bid=Decimal("3766.50"), best_ask=Decimal("3766.55"))
    adapter.quotes["XAUTUSD"] = q_up
    s_res1 = await sync_sliding_grid_with_exchange(
        bot=bot, open_lots=[], repo=repo, adapter=adapter, product=xaut, quote=q_up, book=None,
        exchange_open_orders=[], exch_long_qty=5, wallet_avail_inr=Decimal("500000"), now=now,
        allow_buys=True, immediate_fill_cb=None,
    )
    assert "needs_reconcile" in s_res1 and s_res1["needs_reconcile"] is True
    await sync_sliding_grid_with_exchange(
        bot=bot, open_lots=[], repo=repo, adapter=adapter, product=xaut, quote=q_up, book=None,
        exchange_open_orders=[], exch_long_qty=4, wallet_avail_inr=Decimal("500000"), now=now,
        allow_buys=True, immediate_fill_cb=None,
    )
    assert adapter.sell_calls == 1
    assert "DUPLICATE_CROSSING_SELL_BLOCKED" in (bot.last_safeguard_reason or "")

    # 2. Multi-x 4-rung instant dip sweep with IDENTICAL timestamp -> C finishes at lowest rung B4 ($3765.85)!
    bot_sw = bot.model_copy(update={"bot_id": "bot_sweep4", "center_point_usd": Decimal("3780.97"), "active_buy_orders": [], "active_sell_orders": []})
    bot_sw.stats_inr.total_buys_executed = 0
    await repo.save_bot(bot_sw)
    same_ts = datetime.now(timezone.utc).isoformat()
    sweep_adapter = FakeDeltaExchangeAdapter(initial_wallet_inr=Decimal("500000"))
    sweep_adapter.products[99002] = xaut
    sweep_adapter.quotes["XAUTUSD"] = MarketQuote(symbol="XAUTUSD", ltp=Decimal("3765.00"), mark_price=Decimal("3765.00"), best_bid=Decimal("3764.95"), best_ask=Decimal("3765.00"))
    sweep_adapter.positions[99002] = {"size": 4, "entry_price": Decimal("3771.51"), "margin_inr": Decimal("1280")}
    # Feed fills in REVERSE order (lowest price first, like Delta newest-first!) with identical timestamp and NO client_order_id
    for i, px in enumerate([Decimal("3765.85"), Decimal("3769.62"), Decimal("3773.40"), Decimal("3777.18")], start=1):
        oid = f"oid_sw_{i}"
        await repo.save_order(
            OrderRecord(
                client_order_id=f"coid_sw_{i}", exchange_order_id=oid, bot_id=bot_sw.bot_id,
                environment=EnvironmentProfile.INDIA_MAINNET, symbol="XAUTUSD", product_id=99002,
                side=OrderSide.BUY, limit_price=px, size=1, unfilled_size=1, state="open",
            )
        )
        sweep_adapter.fills.append(
            {"id": f"fill_sw_{i}", "order_id": oid, "product_id": 99002, "side": "buy", "size": 1, "price": str(px), "ts": same_ts}
        )
    rec_sw = await reconcile_bot_with_exchange(bot_sw, repo, sweep_adapter, xaut, run_startup_catchup=False, place_orders=False)
    assert rec_sw["missed_fills_applied"] == 4
    assert bot_sw.stats_inr.total_buys_executed == 4
    assert bot_sw.center_point_usd == Decimal("3765.85")

    # 3. Private WS auth-before-subscribe & channel error detection
    sent_frames: list[dict] = []

    class FakeWsConn:
        async def send(self, txt: str):
            sent_frames.append(json.loads(txt))

    ws_mgr = DeltaWebSocketManager(ws_public_url="", ws_private_url="wss://example.com", api_key="k", api_secret="s")
    ws_mgr._private_ws = FakeWsConn()
    assert ws_mgr._private_subscribed is False
    assert await ws_mgr._handle_private_message(json.dumps({"type": "key-auth", "success": True, "status": "authenticated"})) is False
    assert ws_mgr._private_subscribed is True
    assert len(sent_frames) == 1 and sent_frames[0]["type"] == "subscribe"
    assert {c["name"] for c in sent_frames[0]["payload"]["channels"]} == {"orders", "user_trades", "positions"}
    assert await ws_mgr._handle_private_message(
        json.dumps({"type": "subscriptions", "channels": [{"name": "user_trades", "error": "Unauthorized user"}]})
    ) is True
    assert ws_mgr.private_connected is False
    assert ws_mgr._private_subscribed is False
    clear_crossing_guard(bot.bot_id)


