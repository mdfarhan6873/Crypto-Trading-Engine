# 03 — Delta Exchange India API v2 Integration Specification (`Bot_1`)

> **Companion to:** [PRD.md](./PRD.md)  
> **Scope:** Complete Delta Exchange India REST v2 & WebSocket blueprint (`api.india.delta.exchange`, `cdn.india.deltaex.org`, `socket.india.delta.exchange`), strict exchange compliance rules (rate limits, WAF `User-Agent`, IPv4/IPv6 whitelisting, price bands, `post_only`/`reduce_only`, margin modes, error codes), single aggregated position mechanics, and 18% GST accounting.

---

## 1. Environments & Base Endpoints (Demo Testnet → Real Money Progression)

> **Testing Protocol:** Always validate first on **`PAPER_SIM`** → then on **`INDIA_TESTNET` (Delta Demo Account: `https://demo.delta.exchange` / `https://testnet.delta.exchange`)** → and ONLY promote to **`INDIA_MAINNET` (`https://india.delta.exchange`)** after passing restart/reconciliation soak tests. Note that Delta Demo requires a **separate Demo account signup & Demo-specific API keys**; Live keys do not work on Demo endpoints and vice versa.

| Environment Profile | REST Base URL | Public CDN | Public WebSocket (Market Data) | Private WebSocket (Orders/Fills) |
| :--- | :--- | :--- | :--- | :--- |
| **`PAPER_SIM`** | `https://api.india.delta.exchange` (read-only) | `https://cdn.india.deltaex.org` | `wss://socket.india.delta.exchange` | Local Simulator |
| **`INDIA_TESTNET` (Demo)** | `https://cdn-ind.testnet.deltaex.org` | — | `wss://socket-ind.testnet.deltaex.org` | `wss://socket-ind.testnet.deltaex.org` |
| **`INDIA_MAINNET` (Live)** | `https://api.india.delta.exchange` | `https://cdn.india.deltaex.org` | `wss://socket.india.delta.exchange` | `wss://socket.india.delta.exchange` |
| **`GLOBAL_MAINNET`** | `https://api.delta.exchange` | — | `wss://socket.delta.exchange` | `wss://socket.delta.exchange` |

*Note: Keeping `ws_public_url` and `ws_private_url` as separate connections matches Delta India's dual-socket infrastructure cleanly.*

---

## 2. Delta Exchange India Platform & Compliance Rules (Mandatory)

1. **INR Settlement (`settling_asset: INR`):** Quotes in USD (`BTCUSD`, `ETHUSD`, etc.), while wallet balances, margins, trading fees, GST, funding, and P&L settle in **INR** via Delta India's fixed conversion rate (~`85 INR/USD`, dynamically read from `/v2/assets` & `/v2/wallet/balances`).
2. **Contract & Tick Precision:** Every order MUST quantize prices to exact multiples of `tick_size` and quantities to positive integer contracts (`>= 1`, respecting `contract_value` e.g. `0.001 BTC` and exchange max lot/notional limits).
3. **Fees & 18% GST:** Base `0.02%` Maker / `0.05%` Taker + **18% GST** on trading & liquidation fees (`0.0236%` effective Maker, `0.059%` effective Taker).
4. **Rate Limits & Quotas (Strict Compliance):**
   - **REST Quota:** **20,000 weighted units per fixed 5-minute window** per user/IP. Client MUST read `X-Rate-Limit-Remaining` and `X-RATE-LIMIT-RESET` headers and throttle background polling automatically when remaining budget `< 20%`.
   - **Matching Engine Cap:** Max **500 operations/sec per product**; max **50 orders** per batch call (`POST /v2/orders/batch`).
   - **WebSocket Connections:** Max **150 connections per 5 minutes per IP** (enforced via single multiplexed WS connection + exponential backoff reconnects).
5. **WAF `User-Agent` & IP Whitelisting:**
   - **Mandatory `User-Agent` Header:** Every REST request MUST send a descriptive `User-Agent` (e.g., `Bot1-DeltaIndia-GridEngine/1.0`) to prevent Cloudflare/WAF `403 Forbidden` blocks.
   - **Dual-Stack IP Whitelist:** Support static IPv4 & IPv6 whitelisting on Delta API Keys; surface `ip_not_whitelisted_for_api_key` cleanly in the Settings Diagnostics panel.
6. **Price Protection Bands (Volatility Bands):**
   - Delta rejects orders outside active volatility bands around Mark Price. If a deep-held lot's `reduce_only` Sell limit exceeds the upper band, store it as `WAIT_BAND_ARMED` in MongoDB and submit once Mark Price approaches within band range.
7. **Margin Modes (`Isolated`, `Cross`, `Portfolio`) via `GET /v2/profile`:**
   - Margin mode is an account/sub-account setting and **cannot be changed while any open position or open order exists**. Multi-coin fleets check account margin mode on startup and honor `Cross`/`Portfolio` shared collateral vs `Isolated` per-symbol margin (`POST /v2/positions/change_margin`).

---

## 3. Authentication & Error Handling

- **REST Headers:** `api-key`, `timestamp` (UTC seconds string within `~5s`), `signature` (`HMAC-SHA256(METHOD + timestamp + path + queryString + body)`), `Content-Type: application/json`, `Accept: application/json`, `User-Agent: Bot1-DeltaIndia-GridEngine/1.0`.
- **WebSocket Auth (`key-auth`):** Signs `GET + timestamp + /live`.
- **Error Taxonomy Handling:**
  - `400` Bad Request / `405` Method Not Allowed → fail validation immediately, log `CRITICAL` event.
  - `401` (`invalid_api_key`) / `403` (`ip_not_whitelisted_for_api_key` or WAF block) → pause automated trading, alert UI Settings immediately.
  - `429` Too Many Requests → honor `X-RATE-LIMIT-RESET` + jittered exponential backoff.
  - `post_only` immediate cross rejection → re-peg via `quote_selector.py` against fresh `BestBid`/`BestAsk`.

---

## 4. Core REST API v2 Endpoints & Add/Subtract Order Flow

### 4.1 Market Data & Candles
- `GET /v2/assets`, `GET /v2/products?contract_types=perpetual_futures&states=live`
- `GET /v2/tickers/{symbol}` & `GET /v2/l2orderbook/{symbol}`
- `GET /v2/history/candles` (`symbol`, `resolution`, `start`, `end`, max `2,000` candles per request — paginated chronologically by `backtest_runner.py` to supply 30D–90D historical replays)

### 4.2 Account, INR Margin & Single Net Position
- `GET /v2/profile` & `GET /v2/wallet/balances` (available INR margin checked before every `+Q` dip add)
- `GET /v2/positions/margined?product_ids={id}` — Single aggregated position (`size`, blended `entry_price`, `liquidation_price`, `unrealized_pnl`)
- `GET /v2/fills` & `GET /v2/wallet/transactions` — Cursor-paginated (`before`, `after`, `page_size`) fills, 18% GST debits, and funding settlements
- `POST /v2/orders/leverage` & `POST /v2/positions/change_margin` (`Add Margin`) — Enforces **`leverage: "1"` (1x / 0% borrowed leverage)** by default before starting any bot so positions hold deep crashes without forced liquidation.

### 4.3 Add-on-Dip (`+Q`) & Subtract-on-Profit (`-Q`) Order Lifecycle
- **Single Moving Active `Next Buy`:** 1 resting `post_only: true` Buy Limit at $B_{\text{next}} = C \times (1 - \delta)$ (strictly `<= max_buy_price_usd` when an Upper Buy Limit is set; automatically canceled via `DELETE /v2/orders` whenever market moves above `max_buy_price_usd` so the bot enters `UPPER_LIMIT_SELL_ONLY`). Filling adds `+Q` to Delta's net position and sets $C = E_i$. On profitable sells or `NetContracts == 0` rally trailing, update cleanly via `PUT /v2/orders` (debounced by `trail_order_debounce_pct` = `0.1%`).
- **Per-Lot `reduce_only` Exit Sells (`FIXED_LIMIT_BOOK` vs `TRAILING_TP_FLOOR`):**
  - In `FIXED_LIMIT_BOOK`, each open lot immediately submits a `reduce_only: "true"` GTC Limit Sell (`size: Q`, `limit_price: target_sell_price_usd`) enforcing `sum(open reduce_only sell sizes) <= NetContracts`.
  - In `TRAILING_TP_FLOOR`, once `BestBid >= target_sell_price_usd`, Python tracks `trailing_peak_usd` and submits the `reduce_only` Sell upon `trailing_tp_callback_pct` pullback strictly at `>= target_sell_price_usd`. If the user pauses or stops the bot, `TRAILING_ARMED` lots automatically convert into resting `reduce_only` GTC Limit Sells at `target_sell_price_usd` on Delta so profit protection remains active offline!

---

## 5. Multi-Symbol WebSockets, Safeguard Telemetry & Synchronization

- **Public Channels (Dynamic Multiplexer):** Single persistent WebSocket subscribes/unsubscribes dynamically to `v2/ticker` (`last_price`, `mark_price`, `best_bid`, `best_ask`, `funding_rate`) + `l2_orderbook` (top-5 bid/ask depth) across all active coin bots (`["BTCUSD", "ETHUSD", "SOLUSD", ...]`), directly feeding the **Wide-Spread Guard**, **LTP-Mark Divergence Guard**, and **Extreme 8h Funding Freeze**.
- **Private Channels:** `orders` + `user_trades` + `positions` (`symbols: ["all"]`) routing partial & full fills immediately by `product_id`/`client_order_id` to each coin bot's isolated `asyncio.Lock` (immediate partial-fill Virtual Lot creation).
- **Multi-Coin Concurrency & Symbol Isolation:** Unlimited different coins run concurrently, enforcing **1 active bot per `(environment, symbol)`** on Testnet/Mainnet (`PAPER_SIM` uses isolated per-bot virtual wallets).
- **Startup Gap-Up Sells, Operational Check & Idempotency:** On restart, verify `/v2/products` `trading_status == "operational"`, reconcile fills, sell any overdue lots (`BestBid >= target_sell_price_usd`), promote `C = min(live_LTP, max_buy_price_usd)` if `live_LTP > C`, and use deterministic `client_order_id` (`b1_<bot6>_seq<no4>_<b|s><retry1>`, `<= 32` chars) checked via `GET /v2/orders/client_order_id/{cid}` on timeouts.
