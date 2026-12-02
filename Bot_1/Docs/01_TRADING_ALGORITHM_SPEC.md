# 01 — Trading Algorithm Specification (`Bot_1`)

> **Companion to:** [PRD.md](./PRD.md)  
> **Scope:** Quant mathematical specification for **Add-on-Dip / Subtract-on-Profit** in Delta's single aggregated position, Startup Catch-Up, `max_buy_price_usd` Buy Ceiling, **Trailing Take-Profit with Hard Profit Floor**, Target-Crash Capital Sizing, **7 Execution Safeguards**, and Historical Backtester.

---

## 1. Core Strategy Flow

1. **Path A — Price Moves DOWN From `Recorded Price` ($C$):**
   - When market drops to $B_{\text{next}} = \text{floor\_tick}(C \times (1 - \delta))$ (subject to $B_{\text{next}} \le \text{max\_buy\_price\_usd}$, all 7 Safeguards passing, and free INR margin covering 1 batch), add `+Q` contracts to Delta's single Long position via `SMART_BID_ASK_MAKER`, mint a Virtual Lot (`position_lots`), draw a horizontal **Position Line** on TradingView, set **$C = E_i$**, and shift $B_{\text{next}}$ lower.
2. **Path B — Price Moves UP From `Recorded Price` ($C$) — Live OR After System Was OFF:**
   - **B1 (Sell Open Holdings Until All Qualifying Sold):** Scan open Virtual Lots ascending by profit floor $X_i$. Sell `-Q` (`reduce_only`) any lot meeting its target (`FIXED_LIMIT_BOOK` resting at $X_i$ OR `TRAILING_TP_FLOOR` trailing peak above $X_i$), update **$C = X_{\text{exec}}$**, and reset $B_{\text{next}} = X_{\text{exec}} \times (1 - \delta)$ (capped at `max_buy_price_usd`).
   - **B2 (Promote `Recorded Price` When Above $C$ & Below Ceiling):** If no open sell triggers and `live_LTP > C` (on Startup Catch-Up OR while `NetContracts == 0` live rallies), update **$C = \min(\text{live\_LTP},\ \text{max\_buy\_price\_usd})$**. If `live_LTP > max_buy_price_usd`, freeze buys (`UPPER_LIMIT_SELL_ONLY`) while allowing all open lots to sell normally.
3. **Zero Stop-Loss (`lossStop = DISABLED`) + `1x` Leverage Default:** Open Longs never close in a downturn; `1x` (`0%` borrowed leverage) keeps liquidation near `$0` (`~0.25%` MMR).

---

## 2. Exchange Model vs. Virtual Lot Model

Delta Exchange maintains **1 aggregated Long position** (`NetContracts`) per `product_id`:
- Every dip buy **adds `+Q`** (`NetContracts += Q`); every profitable sell **subtracts `-Q`** (`NetContracts -= Q`) until `NetContracts == 0`.
- MongoDB `position_lots` tracks each `+Q` batch independently (`E_i`, `X_i`, trailing peak, fees+GST, cumulative 8h funding, TradingView line), enforcing:
  $$\sum_{i \in \text{OPEN}} Q_i = \text{NetContracts} \qquad \text{and} \qquad \sum_{\text{open } \text{reduce\_only sells}} \text{size} \le \text{NetContracts}$$

---

## 3. Quant Configuration Parameters

| Parameter | Default | Description |
| :--- | :--- | :--- |
| `symbol` | `"BTCUSD"` | Any live Delta India perpetual symbol (`BTCUSD`, `ETHUSD`, etc.). |
| `ltp_source` / `trigger_start_price` | `"AUTO_LIVE"` / `null` | Live LTP fetch or manual starting/trigger LTP. |
| `max_buy_price_usd` | `null` | **Upper Buy Limit:** Above this price, `UPPER_LIMIT_SELL_ONLY` blocks all new buys while open lots sell normally. |
| `buy_dip_pct` ($\delta$) | `0.01` (`1.0%`) | Percentage drop below $C$ that adds `+Q` contracts. |
| `sell_profit_pct` ($\pi$) | `0.01` (`1.0%`) | Minimum profit floor above $E_i$ (`500 → 510`); min `0.25%` advised vs `0.0472%` Maker+GST. |
| `tp_mode` | `"NET_AFTER_FEES_GST_FUNDING"` | Guarantees net profit $\ge \pi\%$ after Maker fees, `18%` GST & cumulative 8h funding. |
| `exit_mode` | `"FIXED_LIMIT_BOOK"` | `"FIXED_LIMIT_BOOK"` (24/7 resting `reduce_only` GTC at $X_i$) or **`"TRAILING_TP_FLOOR"`** (trails bounce upside above $X_i$). |
| `trailing_tp_callback_pct` | `0.0025` (`0.25%`) | Pullback from rebound peak to trigger sell when `exit_mode == "TRAILING_TP_FLOOR"` (strictly $\ge X_i$). |
| `rally_trail_when_flat` | `true` | Continuously raise $C = \min(\text{live\_LTP}, \text{max\_buy\_price})$ when `NetContracts == 0`. |
| `startup_catchup_center` | `true` | On startup/reconnect, sell overdue profitable lots first, then promote $C$ up to `min(live_LTP, max_buy_price)`. |
| `allow_buy_above_lowest_open` | `true` | Allows adding `-δ` dips below updated $C$ even when lower/adopted holdings are still open. |
| `min_open_gap_pct` | `0.005` (`0.5×δ`) | Anti-clustering guard preventing duplicate buys within `min_open_gap_pct` of an active open lot. |
| `leverage` | **`1`** (`0%` borrowed) | `1x` zero-borrow default (`1x–20x` configurable). |
| `margin_budget_mode` / `max_bot_margin_inr` | `"SHARED_WALLET"` / `null` | Shared wallet pool or isolated INR budget cap per coin bot. |
| `funding_cushion_pct` | `0.05` (`5%`) | Safety INR buffer against multi-year 8h funding bleed (`0%` overrideable). |
| `auto_compound_profits` | `false` | If `true`, adds realized net INR profits into usable dip-buying budget (`PER_BOT_CAP`). |
| `crash_step_widening` | `false` | Optional deep-crash widening (`1x → 1.5x → 2x` step) after `15+` consecutive open lots. |

---

## 4. Profit-Maximization Formulas

### 4.1 Profit-Floor & Funding-Adjusted Exit Price ($X_i$)
Let $t$ = `tick_size`, $C_v$ = `contract_value`, $r_{\text{exit,eff}} = 0.000236$ (Maker `0.02%` + `18%` GST), $\Phi_{\text{in,USD}}$ = entry fee+GST, $\Phi_{\text{fund,USD}}$ = net cumulative 8h funding paid:
$$X_i = \text{ceil\_tick}\left(\frac{E_i \cdot (1 + \pi) + \frac{\Phi_{\text{in,USD}} + \Phi_{\text{fund,USD}}}{Q_i \cdot C_v}}{1 - r_{\text{exit,eff}}},\ t\right)$$

### 4.2 Trailing Take-Profit With Hard Profit Floor (`TRAILING_TP_FLOOR`)
When `exit_mode == "TRAILING_TP_FLOOR"`:
1. While `BestBid < X_i`, lot sits in `TRAILING_ARMED` (monitoring live `BestBid`; also submits a resting safety `reduce_only` Limit Sell when bot pauses or stops).
2. The moment `BestBid >= X_i`, initialize `lot.trailing_peak_usd = BestBid`.
3. Update `lot.trailing_peak_usd = max(lot.trailing_peak_usd, BestBid)` on upward ticks.
4. Trigger condition: **`BestBid <= lot.trailing_peak_usd × (1 - trailing_tp_callback_pct)`**.
5. **Unbreakable Profit Floor Invariant:**
   $$P_{\text{sell}} = \max\left(X_i,\ \text{BestBid}\right)$$
   Submit `reduce_only` Limit Sell at `max(X_i, BestAsk - t)` (or `BestBid` if `BestBid >= X_i` for instant capture). Thus, **a trailing exit NEVER earns less than $X_i$**, while capturing `+2%–5%` surges!

### 4.3 Target-Crash Lot Sizing Formula (Avoiding Idle Cash)
Given `usable_budget_inr` $M$, `leverage` $L$, current `LTP` $P_0$, `buy_dip_pct` $\delta$, and user-chosen **Target Crash Depth** $D \in \{0.30, 0.50, 0.70\}$:
- Expected downward dip count to reach $P_0 \cdot (1 - D)$:
  $$K = \left\lfloor \frac{\ln(1 - D)}{\ln(1 - \delta)} \right\rfloor$$
- Geometric sum factor of notional across $K$ steps: $S = \sum_{k=1}^{K} (1 - \delta)^k = \frac{(1 - \delta)(1 - (1 - \delta)^K)}{\delta}$.
- Suggested contracts per batch $Q^*$:
  $$Q^* = \max\left(1,\ \left\lfloor \frac{M \cdot L}{K_{\text{INR}} \cdot P_0 \cdot C_v \cdot S} \right\rfloor\right)$$
- **Recommended Volatility Presets:**
  - *Large Cap (`BTCUSD`):* `dip = 0.6%`, `sell = 0.8%`, `trailing_callback = 0.2%`
  - *Mid Cap (`ETHUSD`):* `dip = 1.0%`, `sell = 1.25%`, `trailing_callback = 0.3%`
  - *High-Beta Alts (`SOLUSD`, etc.):* `dip = 1.5%`, `sell = 2.25%`, `trailing_callback = 0.4%`

---

## 5. Execution Safeguards & Pre-Existing Holdings Adoption

- **Pre-Existing & Manual Exchange Holdings Sync (`adopt_exchange_surplus_lots`):** On launch or 15s reconciliation, if Delta Exchange holds `exch_qty > local_qty`, surplus contracts are automatically split into Virtual Lots with laddered `sell_profit_pct` targets $\ge$ profit floor above exchange entry cost, selling incrementally on every upward move while adding `+Q` on every dip. Manual exchange closes sync cleanly without halting the engine.

| # | Safeguard | Parameters & Trigger Rule | Engine Action |
| :---: | :--- | :--- | :--- |
| **1** | **Cooldowns Disabled (24/7 Continuous)** | Zero artificial buy cooldowns | Every distinct `-δ` dip triggers cleanly without missing fast dip rebounds. |
| **2** | **Wide-Spread & Thin-Book Guard** | `max_entry_spread_pct = 0.35%`; top-3 ask depth `< 2 × lot_size` | Rejects adding new buys during illiquid flash spreads until book normalizes. |
| **3** | **LTP vs. Mark Divergence Guard** | `|live_LTP - mark_price| / mark_price > 1.0%` (`max_ltp_mark_deviation_pct`) | Blocks single-exchange outlier/fat-finger wicks from falsely triggering buys. |
| **4** | **Extreme 8h Funding Freeze** | `funding_rate_8h > 0.08%` (`max_funding_rate_8h_pause`) | Freezes *new* long buys during euphoric overcrowded funding spikes; existing sells run normally. |
| **5** | **Immediate Partial-Fill Lot Minting** | Any buy fill (`filled_qty >= 1`) before 100% completion | Immediately creates Virtual Lot + `reduce_only` Sell for `filled_qty`; cancels stale remainder if $C$ moves. |
| **6** | **Delta Price Band & Halt Recovery** | Upper TP rejected by Delta price band OR `trading_status != "operational"` | Marks lot `WAIT_BAND_ARMED` (auto-submits sell once Mark moves within band) and pauses buys on halts. |
| **7** | **Dead-Man's Switch, 8s REST Fallback & Alerts** | WS silence `> 8s` (REST fallback); `401` / `403` / reconcile drift | Seamlessly polls REST ticker+L2 every 8s if WS drops; auto-reconnects MongoDB & WS 24/7. |

---

## 6. Historical Candle Backtester (`POST /api/v1/bots/backtest`)

Before deploying INR capital, `backtest_runner.py` replays the exact strategy state machine chronologically over `GET /v2/history/candles` (`1m` or `5m` bars across `7D`, `30D`, or `90D` windows):
- Simulates `O → L → H → C` (conservative intra-candle path on red vs green bars), Maker+18% GST fees (`0.0472%` RT), 8-hour funding ticks, `max_buy_price_usd` ceiling, Velocity Cooldown, and Trailing TP floor.
- Outputs: `net_profit_inr`, `roi_pct`, `annualized_apr_pct`, `total_trades`, `max_open_lots`, `max_capital_deployed_inr`, `max_unrealized_drawdown_inr`, `capital_utilization_pct`, `funding_paid_inr`, and `fees_gst_inr`.

---

## 7. Full State Machine

```mermaid
stateDiagram-v2
    [*] --> ARMED_FLAT : NetContracts = 0 (Center = Start or Startup Catch-Up)
    ARMED_FLAT --> ARMED_FLAT : Rally Trailing (LTP > C & LTP <= max_buy_price -> C = LTP)
    ARMED_FLAT --> HOLDING_ACTIVE : Dip Hit & All 7 Guards Pass -> Add +Q (C = E_1)
    HOLDING_ACTIVE --> HOLDING_ACTIVE : Deeper Dip -> Add +Q (C = E_k)
    HOLDING_ACTIVE --> HOLDING_ACTIVE : Profit Hit (Fixed or Trailing >= X_j) -> Sell -Q (C = X_j)
    HOLDING_ACTIVE --> ARMED_FLAT : Last Lot Sold (NetContracts = 0)
    HOLDING_ACTIVE --> COOLDOWN_VELOCITY : >= 5 Buys in 120s (300s Pause)
    COOLDOWN_VELOCITY --> HOLDING_ACTIVE : Cooldown Expired
    HOLDING_ACTIVE --> FUNDS_EXHAUSTED_HOLDING : Free INR < 1 Batch (Keep Sells Live)
    FUNDS_EXHAUSTED_HOLDING --> HOLDING_ACTIVE : Sell Freed INR or User Added Margin
    HOLDING_ACTIVE --> UPPER_LIMIT_SELL_ONLY : LTP > max_buy_price_usd (0 New Buys)
    ARMED_FLAT --> UPPER_LIMIT_SELL_ONLY : LTP > max_buy_price_usd
    UPPER_LIMIT_SELL_ONLY --> HOLDING_ACTIVE : LTP <= max_buy_price_usd & Holdings > 0
    UPPER_LIMIT_SELL_ONLY --> ARMED_FLAT : LTP <= max_buy_price_usd & Holdings = 0
```
