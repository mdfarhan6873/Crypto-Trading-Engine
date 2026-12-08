export type EnvironmentProfile = "INDIA_MAINNET";

export type BotStatus =
  | "WAITING_TRIGGER"
  | "ARMED_FLAT"
  | "HOLDING_ACTIVE"
  | "COOLDOWN_VELOCITY"
  | "FUNDING_FREEZE"
  | "FUNDS_EXHAUSTED_HOLDING"
  | "UPPER_LIMIT_SELL_ONLY"
  | "PAUSED"
  | "CONTRACT_SIZE_HALTED"
  | "STOPPED";

export interface ProductSpec {
  product_id: number;
  symbol: string;
  contract_type: string;
  tick_size: string;
  contract_value: string;
  maker_commission_rate: string;
  taker_commission_rate: string;
  settling_asset: string;
  quoting_asset: string;
  trading_status: string;
}

export interface MarketQuote {
  symbol: string;
  ltp: string;
  mark_price: string;
  spot_price: string;
  best_bid: string;
  best_ask: string;
  funding_rate_8h: string;
  ts: string;
}

export interface PositionLot {
  lot_id: string;
  bot_id: string;
  sequence_no: number;
  symbol: string;
  entry_price_usd: string;
  contracts: number;
  remaining_contracts: number;
  target_sell_price_usd: string;
  trailing_armed: boolean;
  trailing_peak_usd: string | null;
  exit_order_id: string | null;
  actual_exit_price_usd: string | null;
  entry_fee_inr: string;
  entry_gst_inr: string;
  accrued_funding_inr: string;
  exit_fee_inr: string;
  exit_gst_inr: string;
  net_realized_pnl_inr: string;
  status: string;
  opened_at: string;
  closed_at: string | null;
}

export interface ExecutionPoint {
  event_id: string;
  bot_id: string;
  lot_id: string | null;
  action: "ADD_LONG" | "SUBTRACT_PROFIT" | "STARTUP_CATCHUP" | "RALLY_TRAIL" | "ADOPTED_HOLDINGS" | "EXTERNAL_SYNC";
  contracts_delta: number;
  net_contracts_after: number;
  execution_price_usd: string;
  prev_center_usd: string;
  new_center_usd: string;
  next_buy_after_usd: string | null;
  next_sell_after_usd: string | null;
  net_pnl_inr: string | null;
  executed_at: string;
}

export interface ExchangeOpenOrder {
  id: string;
  client_order_id: string;
  product_id: number;
  symbol: string;
  side: string;
  order_type: string;
  size: number;
  unfilled_size: number;
  limit_price: string | null;
  stop_price: string | null;
  reduce_only: boolean;
  post_only: boolean;
  state: string;
  is_bot_order: boolean;
  created_at?: string | null;
}

export interface TradeFillItem {
  fill_id: string;
  bot_id: string;
  lot_id: string | null;
  client_order_id?: string | null;
  exchange_order_id?: string | null;
  environment: EnvironmentProfile;
  symbol: string;
  side: string;
  price_usd: string;
  size: number;
  role: string;
  fee_inr: string;
  gst_inr: string;
  realized_pnl_inr?: string;
  is_bot_order?: boolean;
  executed_at: string;
}

export interface OrderHistoryItem {
  order_id: string;
  client_order_id?: string | null;
  product_id?: number | null;
  symbol: string;
  side: string;
  order_type: string;
  size: number;
  filled_size: number;
  unfilled_size: number;
  limit_price_usd: string | null;
  avg_fill_price_usd: string | null;
  state: string;
  cancellation_reason?: string | null;
  reduce_only: boolean;
  post_only: boolean;
  is_bot_order: boolean;
  created_at: string;
  updated_at: string;
}

export interface HistorySummary {
  buys_count: number;
  sells_count: number;
  filled_orders_count: number;
  cancelled_orders_count: number;
  total_fees_inr: string;
  total_gst_inr: string;
  realized_pnl_inr: string;
}

export interface PnlLedgerItem {
  event_id: string;
  bot_id: string;
  lot_id: string | null;
  environment: EnvironmentProfile;
  symbol: string;
  event_type: string;
  net_amount_inr: string;
  fee_inr: string;
  gst_inr: string;
  recorded_at: string;
}

export interface GridOrderSlot {
  rung_index: number;
  side: "buy" | "sell";
  target_price_usd: string;
  size: number;
  client_order_id?: string | null;
  exchange_order_id?: string | null;
  state: "open" | "queued_band" | "pending";
}

export interface BotDocument {
  bot_id: string;
  name: string;
  environment: EnvironmentProfile;
  symbol: string;
  product_id: number;
  contract_value?: string | null;
  inr_conversion_rate: string;
  status: BotStatus;
  ltp_source: "AUTO_LIVE" | "MANUAL_START_LTP";
  initial_start_ltp_usd: string;
  trigger_start_price_usd: string | null;
  max_buy_price_usd: string | null;
  center_point_usd: string;
  next_buy_price_usd: string | null;
  next_sell_price_usd: string | null;
  active_buy_exchange_oid?: string | null;
  active_buy_order_price_usd?: string | null;
  active_sell_exchange_oid?: string | null;
  active_sell_order_price_usd?: string | null;
  active_sell_order_size?: number;
  active_buy_orders?: GridOrderSlot[];
  active_sell_orders?: GridOrderSlot[];
  last_safeguard_reason: string | null;
  last_observed_ltp_usd: string | null;
  last_best_bid_usd: string | null;
  last_best_ask_usd: string | null;
  exchange_net_position: {
    net_contracts: number;
    blended_avg_entry_usd: string;
    liquidation_price_usd: string;
    exchange_unrealized_pnl_inr: string;
    margin_used_inr: string;
  };
  strategy_config: {
    strategy_mode?: string;
    buy_dip_pct: string;
    sell_profit_pct: string;
    tp_mode: string;
    exit_mode: string;
    trailing_tp_callback_pct: string;
    grid_window_size?: number;
    rally_trail_when_flat: boolean;
    startup_catchup_center: boolean;
    allow_buy_above_lowest_open: boolean;
    min_open_gap_pct: string;
    order_size_mode: string;
    order_size_value: string;
    leverage: number;
    margin_budget_mode: string;
    max_bot_margin_inr: string | null;
    funding_cushion_pct: string;
    auto_compound_profits: boolean;
    crash_step_widening: boolean;
    buy_until_funds_exhausted: boolean;
    quote_intelligence_mode: string;
  };
  margin_state_inr: {
    used_margin_inr: string;
    wallet_available_inr: string;
    extra_margin_added_inr: string;
    funding_runway_days_est: number | null;
    funds_exhausted: boolean;
  };
  stats_inr: {
    open_lots_count: number;
    open_contracts_total: number;
    total_buys_executed: number;
    total_sells_completed: number;
    net_realized_pnl_inr: string;
    total_fees_inr: string;
    total_gst_inr: string;
    total_funding_inr: string;
    price_improvement_saved_inr: string;
  };
  last_reconciled_at: string;
  created_at?: string;
  updated_at: string;
}

export interface BotDetailResponse {
  bot: BotDocument;
  open_lots: PositionLot[];
  closed_lots: PositionLot[];
  execution_points: ExecutionPoint[];
  trades: TradeFillItem[];
  orders_history?: OrderHistoryItem[];
  history_summary?: HistorySummary;
  history_source?: string;
  pnl_ledger: PnlLedgerItem[];
  exchange_open_orders: ExchangeOpenOrder[];
}

export interface CandleBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export interface ExchangeHoldingItem {
  symbol: string;
  product_id: number;
  size: number;
  side: "long" | "short";
  entry_price_usd: string;
  mark_price_usd: string;
  ltp_usd: string;
  liquidation_price_usd: string;
  margin_inr: string;
  unrealized_pnl_inr: string;
  open_orders_count: number;
  external_ro_sell_qty: number;
  managed_bot_id: string | null;
  managed_bot_status: string | null;
  recorded_center_usd: string | null;
  next_buy_price_usd: string | null;
  next_sell_price_usd: string | null;
}

export interface AccountOverview {
  environment: EnvironmentProfile;
  wallet_connected: boolean;
  error: string | null;
  captured_at: string;
  wallet: {
    available_inr: string;
    total_inr: string;
    used_margin_inr: string;
    position_margin_inr: string;
    unrealized_pnl_inr: string;
    available_usd: string;
    total_usd: string;
  };
  holdings: ExchangeHoldingItem[];
  holdings_count: number;
  realized_24h_pnl_inr?: string;
  realized_24h_trades_count?: number;
  overall_realized_pnl_inr?: string;
}

export interface AuthUser {
  user_id: string;
  email: string;
  display_name: string;
  role: "admin" | "user";
  disabled?: boolean;
  created_at?: string;
}

export interface AuthSessionResponse {
  status: string;
  token: string;
  user: AuthUser;
  has_credentials: boolean;
}

export interface AuthMeResponse {
  user: AuthUser;
  has_credentials: boolean;
  invite_configured: boolean;
  bots_count: number;
}

export interface AdminInviteInfo {
  configured: boolean;
  invite_code: string;
  masked: string;
  source: string;
}

export interface AdminUserSummary extends AuthUser {
  has_credentials: boolean;
  bots_count: number;
}
