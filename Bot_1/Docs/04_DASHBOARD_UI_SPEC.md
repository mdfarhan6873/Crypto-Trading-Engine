# 04 — Next.js Dashboard UI/UX & API Contract Specification (`Bot_1`)

> **Companion to:** [PRD.md](./PRD.md)  
> **Scope:** Next.js App Router UI built on a **Clean Pure-White, Zero-Shadow (`shadow-none`) Institutional Aesthetic** with crisp colored typography, **Expandable Coin-Bot Fleet Cards** (collapsed rules/status summary → expanded interactive **TradingView Lightweight Chart**), Dip-to-Exhaustion Simulation Table, and FastAPI REST/WebSocket contracts.

---

## 1. Visual Design System (Clean White, Zero-Shadow Premium UI)

### 1.1 Surfaces & Elevation Rules (Strict Zero Shadows)
- **No Drop Shadows Anywhere:** `box-shadow: none` (`shadow-none`) strictly enforced on every card, modal, dropdown, button, and chart container. Depth and hierarchy come solely from crisp **`1px solid` hairline borders** and subtle surface contrast.
- **Color Palette:**
  - **Page Canvas:** Pure White `#FFFFFF`
  - **Subtle Secondary Surfaces (Table headers, metric cells, code strips):** `#F8FAFC` (Slate-50)
  - **Hairline Borders:** `#E2E8F0` (`#CBD5E1` on hover/focus)
  - **Primary Text:** Deep Ink `#0F172A` | **Secondary Label Text:** `#64748B`
- **Clean Colored Text & Flat Tinted Status Pills:**
  - **Buy / Profit / Running / Active Long:** Emerald `#059669` text (flat pill `#ECFDF5` bg, `#A7F3D0` border)
  - **Target Sell / Waiting / Testnet:** Amber `#D97706` text (flat pill `#FFFBEB` bg, `#FDE68A` border)
  - **Center Point / Paper / Primary Actions:** Royal Blue `#2563EB` text (flat pill `#EFF6FF` bg, `#BFDBFE` border)
  - **Funds Exhausted / Liquidation Risk / Mainnet Live:** Crimson `#DC2626` text (flat pill `#FEF2F2` bg, `#FECACA` border)
- **Typography:** Clean geometric sans (`Inter` / `Plus Jakarta Sans`) + `JetBrains Mono` with `tabular-nums` for all USD quotes, INR margins, percentages, and Bid/Ask prices.

### 1.2 Persistent Header Strip
- **Environment Pill:** `PAPER SIMULATOR` | `DELTA INDIA TESTNET` | `DELTA INDIA MAINNET — LIVE INR`.
- **Portfolio INR Bar:** Available INR (`₹`), Total Deployed INR Margin (`₹`), Combined Unrealized PnL (`₹`), Total Realized Profit (`₹`, net of fees + 18% GST), and **Delta API Quota Health** (`X-Rate-Limit-Remaining %`, WS Latency `ms`).

---

## 2. Expandable Multi-Coin Grid Layout (`/` Fleet Command Center)

Every coin bot (`BTCUSD`, `ETHUSD`, `SOLUSD`, etc.) renders inside a **responsive CSS Grid layout** (`grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4`) on pure white `#FFFFFF` with `1px` borders (`shadow-none`). When a user expands a bot card (`Expand Chart ▾`), that card spans full grid width (`col-span-full`) so the TradingView chart gets maximum screen space while keeping sibling collapsed cards cleanly arranged in the grid:

### 2.1 Collapsed Grid Card (Default — Rules + Live Status Only, Zero Chart Clutter)
Shows everything the operator needs at a glance with crisp colored labels:
- **Row 1 — Identity & State:**
  - Coin Symbol & Name (`BTCUSD` • `BTC 0.6% Dip / 0.8% Trailing Profit`), Status Badge (`HOLDING_ACTIVE`, `ARMED_FLAT`, `UPPER_LIMIT_SELL_ONLY`, `COOLDOWN_VELOCITY`, `FUNDING_FREEZE`, `FUNDS_EXHAUSTED_HOLDING`, `PAUSED`), Environment Badge.
  - Inline Controls: `Pause / Resume`, `Add Margin`, **`Expand Chart ▾`**.
- **Row 2 — Active Rules & Safeguards Summary (Clean Colored Tags):**
  - `Buy Dip: -0.6%` (Emerald text) | `Exit: +0.8% Net (Trailing 0.2% ↗)` (Amber text) | `Upper Buy Limit: $105,000` (Crimson text) | `Lot: 10 cts` | `Lev: 1x (0% Borrowed)` | `Guards: Velocity · Spread · Mark · Funding ✓` (Emerald flat pill) | `Stop-Loss: OFF (Lifetime Hold)`.
- **Row 3 — Live Position & Price Status Grid:**
  - `Live LTP` | `Mark Price` | `Best Bid / Ask` | **`Recorded Center (C)`** (Blue) | **`Next Buy`** (Emerald) | **`Next Sell`** (Amber)
  - **`Delta Net Position`:** `+30 cts (Blended Avg $88,654 | Liq ~$225 / Funding Runway: 420d)` | **`Open Lots`:** `3 Lines` | **`Margin Used`:** `₹2,26,000` | **`Unrealized PnL`:** `-₹757` | **`Realized Profit`:** `+₹4,048` | **`Price Improvement Saved`:** `+₹204`

### 2.2 Expanded View (Unfolds Highly Interactive TradingView Chart & Details)
Clicking anywhere on the card header or **`Expand Chart ▾`** smoothly expands the card inline to reveal:
1. **Highly Interactive TradingView Lightweight Chart (`lightweight-charts`):**
   - Hydrated with Delta India `/v2/history/candles` (`1m`, `5m`, `15m`, `1h`, `4h`, `1d` selector) + real-time WebSocket tick updates.
   - Interactive crosshair OHLC + spread readout, smooth mousewheel zoom & pan, `Fit Range` button, and toggle switches (`Show Target Sell Lines`, `Show Trade Markers`).
   - **Dynamic Horizontal `PriceLine` Overlays:**
     - **Blue Dashed (`CENTER: $88,209.0`):** Moves live on every Buy, Sell, `STARTUP_CATCHUP`, or `RALLY_TRAIL`.
     - **Crimson Dashed (`BUY CEILING: $105,000`):** Optional Upper Buy Limit line; above this line no new buys occur (`UPPER_LIMIT_SELL_ONLY`).
     - **Emerald Dashed (`NEXT ADD (-1.0%): $87,327.0`):** Active moving dip buy order.
     - **Emerald Solid (1 per Open Virtual Lot):** `LOT #2 (+10) @ $88,209 | TP: $89,091.5` — clears cleanly when that lot sells in profit!
     - **Amber Dotted (Toggleable):** `SELL #2 (+1.0%): $89,091.5` (highlights `TRAILING PEAK: $89,450` when Trailing TP is actively climbing above floor, or `WAIT_BAND_ARMED` if awaiting Delta price band proximity).
   - **Candlestick Markers:** `▲ ADD +10` and `▼ SELL -10 (+₹ Profit)`.
2. **Live L1/L2 Bid/Ask Depth Strip & Safeguard Bar:** Best Bid, Best Ask, Spread (bps), top-5 depth levels, Mark Divergence (`%`), 8h Funding Rate (`%`), and Velocity Cooldown countdown (if active).
3. **Inline Detail Tabs (plus `"Fullscreen Terminal ↗"` link to `/bots/[botId]`):**
   - `Open Virtual Lots` | `Add / Subtract Timeline` | `Completed Lot Profits` | `Quant Analytics, Safeguards & Delta Sync`

---

## 3. Routes & Builder Controls

| Route | View Name | Primary Purpose |
| :--- | :--- | :--- |
| `/` | **Multi-Coin Fleet Command Center** | Portfolio INR bar, **`+ New Coin Bot`**, **`Clone Bot`**, bulk `Pause All / Resume All`, and **Expandable Coin-Bot Cards** |
| `/bots/new` | **Bot Builder & Dip Simulator** | Any-coin selector + independent rules + **Dip-to-Exhaustion Simulation Table** + live TradingView preview |
| `/bots/[botId]` | **Fullscreen TradingView Terminal** | Quick Coin-Bot Switcher sidebar + large interactive TradingView chart, Bid/Ask strip, full Pionex-inspired controls |
| `/trades` | **Execution & INR Profit Ledger** | Filterable across all coins or single bot: `+Q`/`-Q` log, per-lot profit, Maker/Taker fees + 18% GST, CSV export |
| `/health` | **System Health & Live JSON Inspector** | Full diagnostics: MongoDB Atlas ping, Engine Leader Lease, Delta Public/Private WS streams, Rate-Limit quota, Reconciler sync status, `system_events` error log, and **Live Raw JSON Inspector** (`Engine Diagnostics`, `Bot Mongo Doc`, `Ticker/L2 Book`, `Delta REST/WS Audit Ring` with sanitized headers) |
| `/settings` | **Delta India & Compliance Vault** | Encrypted API keys, India/Demo Testnet/Global profile, **`/v2/profile` Margin Mode check**, **IPv4/IPv6 Whitelist diagnostic**, `User-Agent` & Quota monitor |

### Bot Builder, Target-Crash Sizing & 30D/90D Historical Backtester (`/bots/new`)
- **Volatility Presets & Cloning:** One-click presets (`Large-Cap BTC 0.6%/0.8%`, `Mid-Cap ETH 1.0%/1.25%`, `Altcoin 1.5%/2.25%`) or **"Clone Rules from Existing Bot"**.
- **Core Rules:** Coin selector (`BTCUSD`, `ETHUSD`, any live Delta perpetual), Auto-Fetch Live LTP vs Manual Start/Trigger LTP, **Optional `Upper Buy Limit ($)`** (stop buying above top ceiling; sell-only above), `Buy Dip %` ($\delta$), `Sell Profit %` ($\pi$, min `0.25%` guard), **`Exit Mode`** (`Fixed Limit Book` vs `Trailing TP With Profit Floor + Callback %`), `TP Mode` (`Net After Fees, 18% GST & Funding` default), `Rally Trail Center Up When Flat` (`ON`), `Startup Catch-Up` (`ON`), `Anti-Clustering Gap %` (`0.5×δ`).
- **Capital & Crash Sizing:** Leverage (`1x / 0% Borrowed Default`), **Target-Crash Lot Sizing Helper** (pick `-30% / -50% / -70%` crash depth + INR budget to auto-compute optimal lot size & maximize capital utilization), `Funding Runway Cushion %` (`5%` default), **Margin Budget Mode** (`Shared Wallet` vs `Per-Bot Max INR Cap`), **`Auto-Compound Realized Profits`** toggle, and **`Stop-Loss: DISABLED (Lifetime Hold)`** locked pill.
- **Safeguards Panel (All ON by Default, Tunable):** Flash-Crash Velocity Cooldown (`15s` min gap, `5` buys / `120s` → `300s` pause), Max Entry Spread (`0.35%`), Max LTP-Mark Divergence (`1.0%`), Extreme 8h Funding Freeze (`0.08%`), Immediate Partial-Fill Minting, and Dead-Man's Switch Alerts.
- **Right Panel Tabs:** **(1) `Dip-to-Exhaustion Simulation Table`** (`Step 1..Exhausted`, Funding Runway) AND **(2) `Historical Candle Backtester`** (`Test Rules on Last 30D / 90D Delta Candles` → ROI %, APR %, Max Drawdown, Max Open Lots, Capital Utilization %).

---

## 4. FastAPI ↔ Next.js API & Streaming Contract (`/api/v1`)

| Endpoint / Stream | Purpose |
| :--- | :--- |
| `GET /api/v1/health` | Leader lock, Delta Public/Private WS freshness, MongoDB Atlas ping, `X-Rate-Limit-Remaining` |
| `GET /api/v1/system/diagnostics` & `/audit-logs` | Full Engine JSON snapshot, sanitized Delta REST/WS request-response audit ring, & `system_events` errors |
| `GET /api/v1/markets/products`, `/candles`, `/orderbook/{symbol}` | Live perpetual specs, TradingView OHLCV history, `ltp`/`mark`/`best_bid`/`best_ask`/L2 depth |
| `POST /api/v1/bots/simulate-dip-ladder` | Computes Dip-to-Exhaustion Table, Target-Crash Lot Sizing & Funding Runway |
| `POST /api/v1/bots/backtest` | Runs 30D/90D historical Delta candle simulation and returns equity curve & quant metrics |
| `GET/POST /api/v1/bots` & `GET /api/v1/bots/{id}` | Multi-bot fleet state, `exchange_net_position`, `position_lots`, `execution_points`, `safeguards` |
| `POST /api/v1/bots/{id}/pause`, `/resume`, `/add-margin`, `/adjust-params`, `/cancel` | Full lifecycle & INR collateral controls |
| `GET /api/v1/trades/history` & `/export.csv` | Paginated execution history & INR GST/funding CSV |
| `GET/PUT /api/v1/settings/credentials`, `/alerts`, `POST /test-connection` | Encrypted keys, Telegram/Webhook Dead-Man's Switch, IPv4/IPv6 & `/v2/profile` check |
| `WS /api/v1/stream` | `market_quote`, `center_updated`, `lot_added`, `trailing_peak_updated`, `lot_subtracted_profit`, `safeguard_triggered`, `bot_status_changed`, `rate_limit_status` |
