# Product Requirements Document (PRD): Delta India Quant Dynamic Center-Point Bot (`Bot_1`)

| Field | Value |
| :--- | :--- |
| **Product Name** | Delta India Quant Dynamic Dip & Center-Point Long Futures Bot (`Bot_1`) |
| **Document Version** | 7.0.0 |
| **Status** | Production-Blueprint — Quant Hardened (Zero-Borrow 1x, Upper Buy Limit, Trailing TP, 7 Safeguards & Backtester) |
| **Last Updated** | 2026-11-30 |
| **Primary Exchange** | **Delta Exchange India** (`api.india.delta.exchange` / Testnet / Global Option) |
| **Tech Stack** | Next.js + **TradingView Lightweight Charts** (Pure White Zero-Shadow UI), Python 3.11+ / FastAPI / Asyncio, MongoDB |

---

## Companion Technical Specifications

1. [Trading Algorithm Specification](./01_TRADING_ALGORITHM_SPEC.md) — Complete quant math: Dynamic Center-Point (`Down → Buy → Up → Sell`), Startup Catch-Up, `max_buy_price_usd` Buy Ceiling, **Trailing Take-Profit with Profit Floor**, `1x` Zero-Borrow + Funding Runway, 7 Execution Safeguards, and Historical Candle Backtesting.
2. [System Architecture & MongoDB Schema](./02_SYSTEM_ARCHITECTURE_AND_DB_SCHEMA.md) — Service topology, L1/L2 Bid/Ask & Mark-Price pipeline, crash recovery, backtest engine, and complete MongoDB schemas (`bots`, `position_lots`, `execution_points`, `orders`, `trades`, `pnl_ledger`, `backtest_runs`).
3. [Delta Exchange API Specification](./03_DELTA_EXCHANGE_API_SPEC.md) — Delta Exchange India REST v2 & WebSocket compliance (`20,000/5m` quota, `User-Agent`, IPv4/IPv6 whitelist, Price Bands, `post_only`/`reduce_only`, Margin Modes, `/v2/history/candles`, INR settlement, and 18% GST).
4. [Next.js Dashboard UI/UX Specification](./04_DASHBOARD_UI_SPEC.md) — **Pure White Zero-Shadow (`shadow-none`) Premium UI**, **Expandable Coin-Bot Cards** (collapsed rules/status → expanded interactive TradingView Chart), 30-Day Historical Backtester, Dip-to-Exhaustion Simulator, and Quant Analytics.

---

## 1. Executive Summary

### 1.1 Product Vision
Build an institutional-grade, self-hosted **Quant Dynamic Center-Point Long Futures Trading Engine** for **Delta Exchange India** (`BTCUSD`, `ETHUSD`, and any live perpetual futures contract).

On Delta Exchange, all buys and sells on a symbol aggregate into **one single net position** (`NetContracts`). Every dip buy **adds** `+lot_size` contracts into that position, and every profitable sell **subtracts** `-lot_size` contracts (`reduce_only`) until **all holdings are sold (`0` contracts)** or **available INR margin exhausts**. `Bot_1` maps each dip fill to an independent **Virtual Lot (`position_lots`)** in MongoDB, renders each open lot as its own live horizontal line on **TradingView Lightweight Charts**, and protects capital through **7 automated quant safeguards**.

### 1.2 Core Strategy & Profit Maximization Architecture
1. **Dynamic `Recorded Price` (`Center Point`, $C$):**
   - Starts at fetched live LTP or user-defined Start/Trigger LTP.
   - Updates immediately to the execution price of every Buy OR Sell, plus **Startup Catch-Up** (selling overdue profitable lots first, then promoting $C = \text{live\_LTP}$ if above stale $C$) and **Flat Rally Trailing** (when `0` contracts are held).
2. **`Down → Buy` / `Up → Sell` (Zero Stop-Loss, `1x` Zero-Borrow Default):**
   - **Buy on Dip:** Adds `+lot_size` at $C \times (1 - \text{buy\_dip\_pct})$ via Smart Bid/Ask Maker pricing (`0.0236%` fee incl. 18% GST), drawing a horizontal **Position Line** on TradingView.
   - **Profit-Only Exit (`FIXED_LIMIT_BOOK` OR `TRAILING_TP_FLOOR`):** Every lot carries an unbreakable minimum profit floor $X_i = E_i \times (1 + \text{sell\_profit\_pct})$ adjusted for Maker fees, `18%` GST, and cumulative 8-hour funding (`NET_AFTER_FEES_GST_FUNDING`). With **Trailing Take-Profit** enabled, rebounds exceeding $X_i$ trail upward (`0.25%` callback) to capture `+2%–5%` surges while never closing below $X_i$.
   - **No Stop-Loss (`lossStop = DISABLED`) + `1x` Leverage:** Positions are 100% cash-backed (`P_liq` near `$0`) and never closed in a downturn, guarded by a `5%` Funding Runway Cushion.
3. **Upper Buy Limit (`max_buy_price_usd`):**
   - Per-bot price ceiling preventing top-of-cycle traps. Above `max_buy_price_usd`, the bot enters **`UPPER_LIMIT_SELL_ONLY`**—blocking all new buys while letting open lots sell in profit, resuming buys automatically once price returns `<= max_buy_price_usd`.
4. **Target-Crash Capital Sizing & Optional Auto-Compounding:**
   - Pre-flight **Target Crash Coverage** (`-30% / -50% / -70%`) calculates ideal lot size so capital isn't left idle; optional `auto_compound_profits` reinvests realized INR profits into future dip capacity.
5. **Seven Institutional Safeguards (Always Protecting Capital):**
   - (1) **Flash-Crash Velocity Cooldown** (`min_seconds_between_buys` + burst breaker);
   - (2) **Wide-Spread & Thin-Book Block** (`max_entry_spread_pct`);
   - (3) **LTP vs. Mark Price Divergence Guard** (blocks single-exchange wick traps);
   - (4) **Extreme 8h Funding Freeze** (pauses *new* longs when funding spikes > threshold);
   - (5) **Immediate Partial-Fill Lot Protection** (immediately mints Virtual Lot + `reduce_only` sell on partial fills);
   - (6) **Delta Price Band Arming (`WAIT_BAND_ARMED`) & Product Status Check**;
   - (7) **Dead-Man's Switch / Offline Webhook Alerts** (Telegram/Discord alerts on WS loss or errors).

---

## 2. Goals & Non-Goals

| ID | Goal |
| :--- | :--- |
| **G-1** | **Single Net-Position Add/Subtract Engine:** Add `+Q` per dip and subtract `-Q` (`reduce_only`) per profitable exit until `0` holdings remain or INR budget exhausts. |
| **G-2** | **Never Stranded & Never Trapped at Cycle Tops:** Startup catch-up + Flat Rally Trailing prevent stale low centers; `max_buy_price_usd` stops new buys above cycle tops (`UPPER_LIMIT_SELL_ONLY`). |
| **G-3** | **Maximize Bounce Upside & Capital Efficiency:** Trailing TP (`>= floor`), Target-Crash Lot Sizing, optional `auto_compound_profits`, and `SMART_BID_ASK_MAKER` fee savings. |
| **G-4** | **All-Weather Risk & Delta Compliance:** `1x` zero-borrow default, `NET_AFTER_FEES_GST_FUNDING` exit targets, 7 execution guards, and strict Delta India REST/WS/WAF/band compliance. |
| **G-5** | **Historical Backtester + Expandable Flat White Dashboard:** Test rules on 30–90 days of Delta candles before launching; monitor unlimited coin bots via clean zero-shadow expandable cards with interactive TradingView charts. |

**Non-Goals (v1.0):** Automated stop-loss closing, Short-side grids, concurrent live bots on the exact same `(environment, symbol)`.

---

## 3. Functional Requirements Summary

- **FR-1 (Multi-Coin Fleet & Independent Rules):** Launch, clone, pause, resume, or stop independent coin bots (`BTCUSD`, `ETHUSD`, `SOLUSD`, etc.) with custom `buy_dip_pct`, `sell_profit_pct`, `exit_mode` (`FIXED_LIMIT_BOOK` vs `TRAILING_TP_FLOOR`), `max_buy_price_usd`, `leverage`, and `Shared Wallet` vs `Per-Bot INR Cap`.
- **FR-2 (Historical Backtesting & Dip-to-Exhaustion Simulator):** Run on-demand simulations over Delta `/v2/history/candles` (`30D/90D`) outputting net INR profit, win count, max open lots, max drawdown, funding estimate, and capital utilization % alongside the step-by-step exhaustion table.
- **FR-3 (7 Automated Safeguards, Demo-First Rollout & Turn-Off/On Robustness):** Enforce velocity cooldown, spread cap, LTP-Mark divergence guard, extreme funding freeze, immediate partial-fill protection, `WAIT_BAND_ARMED` band handling, and idempotent startup reconciliation (converting `TRAILING_ARMED` exits to resting `reduce_only` limits on shutdown and recovering cleanly from abrupt power loss with zero duplicate orders). Always validate on `PAPER_SIM` → **Delta India Demo (`demo.delta.exchange` / `cdn-ind.testnet.deltaex.org`)** before real funds (`INDIA_MAINNET`).
- **FR-4 (Clean White Zero-Shadow CSS Grid UI, Expandable Charts & JSON Health Inspector):** Pure `#FFFFFF` canvas, `1px` borders, `shadow-none` everywhere, colored semantic text. On `/`, coin bots arrange in a **responsive CSS Grid (`grid-cols-1 md:grid-cols-2 xl:grid-cols-3`)**: collapsed cards show rules + live position status only; expanding a card spans full grid width (`col-span-full`) into an interactive TradingView chart. Includes a dedicated **System Health & Live Raw JSON Inspector (`/health` + Drawer)** to verify MongoDB Atlas ping, Delta Public/Private WS streams, rate limits, reconciler status, and exact live JSON payloads.
