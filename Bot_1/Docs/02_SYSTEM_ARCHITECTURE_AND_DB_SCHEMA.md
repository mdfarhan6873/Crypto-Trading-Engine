# 02 — System Architecture & MongoDB Schema Specification (`Bot_1`)

> **Companion to:** [PRD.md](./PRD.md)  
> **Scope:** Service architecture bridging Delta's single aggregated position with MongoDB's **Virtual Lot (`position_lots`) Ledger**, TradingView chart line persistence, and full MongoDB collection schemas & indexes.

---

## 1. Repository & Project Layout

```text
Crypto Trading Engine/
└── Bot_1/
    ├── Docs/                                   # PRD & Technical Specifications
    ├── Engine/                                 # Python 3.11+ Async Trading Engine
    │   ├── pyproject.toml
    │   ├── .env.example
    │   └── app/
    │       ├── main.py                         # FastAPI entrypoint + leader lock
    │       ├── config.py
    │       ├── core/
    │       │   ├── center_engine.py            # Center Point (C), +Q dip add, -Q subtract & Trailing TP
    │       │   ├── safeguards.py               # 7 Execution Safeguards (velocity, spread, mark div, funding)
    │       │   ├── quote_selector.py           # Intelligent Bid/Ask & L2 depth evaluator
    │       │   ├── dip_simulator.py            # Dip-to-Exhaustion table, crash sizing & liquidation math
    │       │   ├── backtest_runner.py          # Historical Delta candle strategy simulator
    │       │   ├── orchestrator.py             # Multi-bot asyncio manager + per-bot locks
    │       │   └── reconciler.py               # Verifies sum(open_lots) == Delta net position
    │       ├── adapters/
    │       │   ├── base.py
    │       │   ├── delta_rest.py
    │       │   ├── delta_ws.py
    │       │   └── paper_exchange.py           # Simulates single aggregated position + INR wallet
    │       ├── db/
    │       │   ├── client.py
    │       │   └── repositories/
    │       └── api/
    │           ├── routes_bots.py
    │           ├── routes_markets.py
    │           ├── routes_trades.py
    │           ├── routes_settings.py
    │           ├── routes_system.py            # /system/diagnostics, /audit-logs, raw JSON snapshots
    │           └── ws_stream.py
    ├── Dashboard/                              # Next.js 15+ (TradingView Lightweight Charts)
    └── docker-compose.yml
```

---

## 2. System Architecture & Net-Position Synchronization

```mermaid
flowchart TB
    UI["Next.js + TradingView Chart (Exchange Net Position Bar + Virtual Lot Lines)"] <-->|REST + WS| FastAPI["Python FastAPI Control Plane"]
    FastAPI --> Orch["Bot Orchestrator (Per-Bot asyncio.Lock)"]
    Mkt["Delta Public WS (v2/ticker + l2_orderbook)"] -->|LTP + Best Bid/Ask| Quote["Smart Bid/Ask Quote Selector"]
    Quote --> Orch
    Orch --> Math["Center-Point & Virtual Lot Engine"]
    Orch --> Exec["Delta India REST/Private WS or Paper Sim"]
    Orch -->|Decimal128 Atomic Writes| Mongo[("MongoDB 7.x")]
    Recon["15s Reconciler: sum(open_lots) == Delta Net Position"] <--> Exec
    Recon --> Mongo
```

- **Exchange Reality:** Delta holds **1 net position** per `product_id`. Every buy adds `+Q` contracts; every `reduce_only` sell subtracts `-Q` contracts until `0`. Multiple different coins (`BTCUSD`, `ETHUSD`, `SOLUSD`, etc.) run concurrently in isolated per-bot tasks inside `BotOrchestrator`, sharing multiplexed Delta Public/Private WebSocket connections and a serialized `wallet_margin_lock` so simultaneous dips across coins never double-spend the last INR margin.
- **Database Reality (MongoDB Atlas + TLS):** MongoDB `position_lots` stores every individual `+Q` slice (`E_i`, `target_sell_price_usd`, `chart_line`, `net_realized_pnl_inr`) while `bots.exchange_net_position` mirrors Delta's live aggregated `size`, `blended_avg_entry`, and `liquidation_price`. Uses Motor + `pymongo[srv]` + `certifi` TLS for Atlas `mongodb+srv://` connections.
- **Power-Off / Restart Robustness Contract:**
  1. *Graceful Shutdown (`SIGTERM`/`SIGINT`):* Converts any `TRAILING_ARMED` lots into resting `reduce_only` Limit Sells at `target_sell_price_usd`, flushes final bot snapshots, and releases `engine_locks`.
  2. *Crash / Hard Power-Off Recovery:* On startup, stale `engine_locks` (>15s TTL) auto-expire; engine loads active bots, queries `/v2/orders?state=open`, `/v2/fills`, `/v2/positions/margined`, and `/v2/wallet/balances`; deduplicates fills idempotently by `(fill_id, environment)` and `client_order_id` (zero double-counting across restarts); restores missing `reduce_only` sells; executes `STARTUP_CATCHUP`; and resumes live streaming automatically.
- **Live Diagnostic Ring Buffer:** Keeps the latest 50 sanitized Delta REST/WS request-response JSON payloads in memory (and `system_events` errors in MongoDB) to power the dashboard's **System Health & Raw JSON Inspector**.

---

## 3. MongoDB Collection Schemas & Indexes

> **Database Name:** `delta_grid_bot`

### 3.1 `bots` — Bot Configuration, Center State & Exchange Net Snapshot
```json
{
  "_id": "ObjectId('674a1c...')",
  "bot_id": "bot_btc_in_01",
  "name": "BTC 1% Dip / 1% Profit Rolling",
  "environment": "INDIA_TESTNET",
  "platform_region": "INDIA",
  "symbol": "BTCUSD",
  "product_id": 27,
  "settling_asset": "INR",
  "inr_conversion_rate": "Decimal128('85.0')",
  "trend": "long",
  "loss_stop_enabled": false,
  "status": "HOLDING_ACTIVE",
  "ltp_source": "AUTO_LIVE",
  "initial_start_ltp_usd": "Decimal128('90000.0')",
  "trigger_start_price_usd": null,
  "max_buy_price_usd": "Decimal128('105000.0')",
  "center_point_usd": "Decimal128('88209.0')",
  "next_buy_price_usd": "Decimal128('87327.0')",
  "next_sell_price_usd": "Decimal128('89091.5')",
  "active_buy_client_oid": "b1_9f2a1c_seq003_b",
  "active_buy_exchange_oid": "238472110",
  "exchange_net_position": {
    "net_contracts": 20,
    "blended_avg_entry_usd": "Decimal128('88654.5')",
    "liquidation_price_usd": "Decimal128('44550.0')",
    "exchange_unrealized_pnl_inr": "Decimal128('-757.35')",
    "margin_used_inr": "Decimal128('75356.30')",
    "synced_at": "ISODate('2026-11-30T14:00:00Z')"
  },
  "strategy_config": {
    "buy_dip_pct": "Decimal128('0.01')",
    "sell_profit_pct": "Decimal128('0.01')",
    "tp_mode": "NET_AFTER_FEES_GST_FUNDING",
    "exit_mode": "TRAILING_TP_FLOOR",
    "trailing_tp_callback_pct": "Decimal128('0.0025')",
    "rally_trail_when_flat": true,
    "startup_catchup_center": true,
    "allow_buy_above_lowest_open": false,
    "trail_order_debounce_pct": "Decimal128('0.001')",
    "min_open_gap_pct": "Decimal128('0.005')",
    "order_size_mode": "CONTRACTS",
    "order_size_value": "Decimal128('10')",
    "leverage": 1,
    "margin_budget_mode": "SHARED_WALLET",
    "max_bot_margin_inr": null,
    "funding_cushion_pct": "Decimal128('0.05')",
    "auto_compound_profits": false,
    "crash_step_widening": false,
    "buy_until_funds_exhausted": true,
    "reserve_buffer_inr": "Decimal128('0.00')",
    "max_open_lots": null,
    "quote_intelligence_mode": "SMART_BID_ASK_MAKER",
    "max_spread_bps": "Decimal128('5.0')",
    "gst_rate": "Decimal128('0.18')",
    "safeguards": {
      "min_seconds_between_buys": 15,
      "burst_max_buys": 5,
      "burst_window_sec": 120,
      "burst_cooldown_sec": 300,
      "max_entry_spread_pct": "Decimal128('0.0035')",
      "min_top_book_depth_multiplier": "Decimal128('2.0')",
      "max_ltp_mark_deviation_pct": "Decimal128('0.01')",
      "max_funding_rate_8h_pause": "Decimal128('0.0008')"
    }
  },
  "margin_state_inr": {
    "allocated_margin_inr": "Decimal128('250000.00')",
    "extra_margin_added_inr": "Decimal128('0.00')",
    "used_margin_inr": "Decimal128('150712.60')",
    "bot_remaining_cap_inr": null,
    "wallet_available_inr": "Decimal128('99287.40')",
    "funding_runway_days_est": 420,
    "funds_exhausted": false
  },
  "stats_inr": {
    "open_lots_count": 2,
    "open_contracts_total": 20,
    "total_buys_executed": 2,
    "total_sells_completed": 0,
    "net_realized_pnl_inr": "Decimal128('0.00')",
    "total_fees_inr": "Decimal128('30.14')",
    "total_gst_inr": "Decimal128('5.43')",
    "total_funding_inr": "Decimal128('0.00')"
  },
  "last_reconciled_at": "ISODate('2026-11-30T14:00:00Z')",
  "updated_at": "ISODate('2026-11-30T14:00:00Z')"
}
```
- **Indexes:** `{ "bot_id": 1 }` (unique), `{ "status": 1, "environment": 1 }`, `{ "symbol": 1, "status": 1 }`

---

### 3.2 `position_lots` — Virtual Dip Lots Inside the Single Delta Net Position
Each `+Q` dip buy adds one Virtual Lot document (and draws 1 horizontal line on TradingView); each `-Q` profitable sell closes that specific Virtual Lot until `0` lots remain (`NetContracts == 0`).
```json
{
  "_id": "ObjectId('...')",
  "lot_id": "lot_btc_01_0002",
  "bot_id": "bot_btc_in_01",
  "sequence_no": 2,
  "environment": "INDIA_TESTNET",
  "symbol": "BTCUSD",
  "product_id": 27,
  "contract_value": "Decimal128('0.001')",
  "center_before_entry_usd": "Decimal128('89100.0')",
  "entry_order_id": "ord_991950",
  "entry_client_oid": "b1_9f2a1c_seq002_b",
  "bid_at_entry": "Decimal128('88208.5')",
  "ask_at_entry": "Decimal128('88209.5')",
  "entry_price_usd": "Decimal128('88209.0')",
  "contracts": 10,
  "remaining_contracts": 10,
  "target_sell_price_usd": "Decimal128('89091.5')",
  "trailing_armed": false,
  "trailing_peak_usd": null,
  "exit_order_id": "ord_991955",
  "exit_client_oid": "b1_9f2a1c_seq002_s",
  "actual_exit_price_usd": null,
  "entry_fee_inr": "Decimal128('14.99')",
  "entry_gst_inr": "Decimal128('2.70')",
  "accrued_funding_inr": "Decimal128('0.00')",
  "exit_fee_inr": "Decimal128('0')",
  "exit_gst_inr": "Decimal128('0')",
  "net_realized_pnl_inr": "Decimal128('0')",
  "chart_line": {
    "visible": true,
    "entry_line_color": "#059669",
    "tp_line_color": "#D97706",
    "label": "LOT #2 (+10) @ $88,209"
  },
  "status": "EXIT_PLACED",
  "opened_at": "ISODate('2026-11-30T13:58:10Z')",
  "closed_at": null
}
```
*(Lot `status` values: `"OPEN_ACTIVE"`, `"WAIT_BAND_ARMED"` [when target exceeds Delta volatility band and awaits price proximity], `"EXIT_PLACED"`, `"CLOSED_PROFIT"`, `"MANUAL_CLOSED"`, `"EXTERNAL_RECONCILED"`.)*
- **Indexes:** `{ "lot_id": 1 }` (unique), `{ "bot_id": 1, "status": 1, "target_sell_price_usd": 1 }`, `{ "bot_id": 1, "closed_at": -1 }`

---

### 3.3 `execution_points` — Add/Subtract Timeline & Chart Markers
```json
{
  "_id": "ObjectId('...')",
  "event_id": "exec_0042",
  "bot_id": "bot_btc_in_01",
  "lot_id": "lot_btc_01_0002",
  "action": "ADD_LONG",
  "contracts_delta": 10,
  "net_contracts_after": 20,
  "execution_price_usd": "Decimal128('88209.0')",
  "prev_center_usd": "Decimal128('89100.0')",
  "new_center_usd": "Decimal128('88209.0')",
  "next_buy_after_usd": "Decimal128('87327.0')",
  "next_sell_after_usd": "Decimal128('89091.5')",
  "executed_at": "ISODate('2026-11-30T13:58:10Z')"
}
```
*(Actions: `"ADD_LONG"` on buy dip, `"SUBTRACT_PROFIT"` on profitable exit, `"STARTUP_CATCHUP"` when offline gap promotes Center, `"RALLY_TRAIL"` when flat Center trails upward.)*

### 2.1 Startup & Reconnect Catch-Up Sequence
1. Reconcile offline fills/cancels via Delta `/v2/orders`, `/v2/fills`, `/v2/positions/margined`.
2. Scan remaining open `position_lots` ascending by `target_sell_price_usd`: sell any lot where `BestBid >= target_sell_price_usd` (`SUBTRACT_PROFIT`), updating `center_point_usd`.
3. If `startup_catchup_center == true` and `live_LTP > center_point_usd` (after all qualifying sells complete), update `center_point_usd = live_LTP` (`STARTUP_CATCHUP`), compute `next_buy_price_usd = live_LTP × (1 - buy_dip_pct)`, and submit/update the active Buy Limit order.

---

### 3.4 Remaining Core Collections
- **`orders`:** Every `POST /v2/orders`, `PUT /v2/orders`, and cancel (`client_order_id` unique, `exchange_order_id`, `lot_id`, `state`).
- **`trades`:** Delta execution fills (`fill_id`, `lot_id`, `side`, `price_usd`, `size`, `role`, `fee_inr`, `gst_inr`, `executed_at`).
- **`pnl_ledger`:** True per-lot INR profits, fees, 18% GST, funding settlements, and `EXTRA_MARGIN_ADDED`.
- **`price_ticks`:** Time-Series (`ts`, `symbol`, `ltp`, `best_bid`, `best_ask`, `funding_rate`, 30-day TTL).
- **`products_cache`**, **`exchange_credentials`**, **`system_events`**, and **`engine_locks`**.
- **`backtest_runs`:** Persists historical Delta candle replay simulations (`backtest_id`, `symbol`, `lookback_days`, `params_snapshot`, `net_profit_inr`, `roi_pct`, `apr_pct`, `max_open_lots`, `max_drawdown_inr`, `capital_utilization_pct`, `created_at`).
- **`alert_settings`:** Telegram/Discord/Webhook endpoints and Dead-Man's Switch heartbeat thresholds.
