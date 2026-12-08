"""Core Pydantic v2 domain models for Bot_1 Trading Engine."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


DEFAULT_ADMIN_USER_ID = "usr_admin"


class UserAccount(BaseModel):
    user_id: str
    email: str
    display_name: str
    password_hash: str
    role: Literal["admin", "user"] = "user"
    disabled: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class EnvironmentProfile(str, Enum):
    INDIA_MAINNET = "INDIA_MAINNET"


class BotStatus(str, Enum):
    WAITING_TRIGGER = "WAITING_TRIGGER"
    ARMED_FLAT = "ARMED_FLAT"
    HOLDING_ACTIVE = "HOLDING_ACTIVE"
    COOLDOWN_VELOCITY = "COOLDOWN_VELOCITY"
    FUNDING_FREEZE = "FUNDING_FREEZE"
    FUNDS_EXHAUSTED_HOLDING = "FUNDS_EXHAUSTED_HOLDING"
    UPPER_LIMIT_SELL_ONLY = "UPPER_LIMIT_SELL_ONLY"
    PAUSED = "PAUSED"
    CONTRACT_SIZE_HALTED = "CONTRACT_SIZE_HALTED"
    STOPPED = "STOPPED"


class LotStatus(str, Enum):
    OPEN_ACTIVE = "OPEN_ACTIVE"
    WAIT_BAND_ARMED = "WAIT_BAND_ARMED"
    TRAILING_ARMED = "TRAILING_ARMED"
    EXIT_PLACED = "EXIT_PLACED"
    CLOSED_PROFIT = "CLOSED_PROFIT"
    MANUAL_CLOSED = "MANUAL_CLOSED"
    EXTERNAL_RECONCILED = "EXTERNAL_RECONCILED"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class ProductSpec(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    product_id: int
    symbol: str
    contract_type: str = "perpetual_futures"
    tick_size: Decimal
    contract_value: Decimal
    maker_commission_rate: Decimal = Decimal("0.0002")
    taker_commission_rate: Decimal = Decimal("0.0005")
    initial_margin: Decimal = Decimal("0.01")
    maintenance_margin: Decimal = Decimal("0.0025")
    settling_asset: str = "INR"
    quoting_asset: str = "USD"
    trading_status: str = "operational"


class MarketQuote(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    symbol: str
    ltp: Decimal
    mark_price: Decimal
    spot_price: Decimal = Decimal("0")
    best_bid: Decimal
    best_ask: Decimal
    funding_rate_8h: Decimal = Decimal("0")
    ts: datetime = Field(default_factory=utc_now)


class OrderBookLevel(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    price: Decimal
    size: Decimal


class L2OrderBook(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    symbol: str
    bids: list[OrderBookLevel] = Field(default_factory=list)
    asks: list[OrderBookLevel] = Field(default_factory=list)
    ts: datetime = Field(default_factory=utc_now)

    @property
    def top_bid_depth(self) -> Decimal:
        return sum((lvl.size for lvl in self.bids[:3]), Decimal("0"))

    @property
    def top_ask_depth(self) -> Decimal:
        return sum((lvl.size for lvl in self.asks[:3]), Decimal("0"))


class SafeguardsConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="ignore")

    # Cooldown period removed so fast dip opportunities are never missed
    enable_cooldown: bool = False
    min_seconds_between_buys: int = Field(default=0, ge=0)
    burst_max_buys: int = Field(default=0, ge=0)
    burst_window_sec: int = Field(default=120, ge=10)
    burst_cooldown_sec: int = Field(default=0, ge=0)
    max_entry_spread_pct: Decimal = Field(default=Decimal("0.0035"), ge=Decimal("0"))
    min_top_book_depth_multiplier: Decimal = Field(default=Decimal("2.0"), ge=Decimal("0"))
    max_ltp_mark_deviation_pct: Decimal = Field(default=Decimal("0.01"), ge=Decimal("0"))
    max_funding_rate_8h_pause: Decimal = Field(default=Decimal("0.0008"), ge=Decimal("0"))


class StrategyConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="ignore")

    strategy_mode: Literal["RECORDED_POINT_GRID", "PROFIT_FLOOR_LOTS"] = "RECORDED_POINT_GRID"
    buy_dip_pct: Decimal = Field(default=Decimal("0.01"), gt=Decimal("0"), lt=Decimal("0.5"))
    sell_profit_pct: Decimal = Field(default=Decimal("0.01"), gt=Decimal("0"), lt=Decimal("5"))
    tp_mode: Literal["STRICT_GROSS_PCT", "NET_AFTER_FEES_GST_FUNDING"] = "STRICT_GROSS_PCT"
    exit_mode: Literal["FIXED_LIMIT_BOOK", "TRAILING_TP_FLOOR"] = "FIXED_LIMIT_BOOK"
    trailing_tp_callback_pct: Decimal = Field(default=Decimal("0.0025"), ge=Decimal("0"))
    grid_window_size: int = Field(default=5, ge=1, le=5)
    rally_trail_when_flat: bool = True
    startup_catchup_center: bool = True
    allow_buy_above_lowest_open: bool = True
    trail_order_debounce_pct: Decimal = Field(default=Decimal("0.001"), ge=Decimal("0"))
    min_open_gap_pct: Decimal = Field(default=Decimal("0.005"), ge=Decimal("0"))
    order_size_mode: Literal["CONTRACTS", "USD_NOTIONAL", "BASE_COIN", "INR_MARGIN_PER_STEP"] = "CONTRACTS"
    order_size_value: Decimal = Field(default=Decimal("10"), gt=Decimal("0"))
    leverage: int = Field(default=1, ge=1, le=20)
    margin_budget_mode: Literal["SHARED_WALLET", "PER_BOT_CAP"] = "SHARED_WALLET"
    max_bot_margin_inr: Decimal | None = Field(default=None, ge=Decimal("0"))
    funding_cushion_pct: Decimal = Field(default=Decimal("0.05"), ge=Decimal("0"), lt=Decimal("0.95"))
    auto_compound_profits: bool = False
    crash_step_widening: bool = False
    buy_until_funds_exhausted: bool = True
    max_open_lots: int | None = Field(default=None, ge=1)
    quote_intelligence_mode: Literal["SMART_BID_ASK_MAKER", "SMART_BID_ASK_FAST"] = "SMART_BID_ASK_MAKER"
    max_spread_bps: Decimal = Field(default=Decimal("5.0"), ge=Decimal("0"))
    gst_rate: Decimal = Field(default=Decimal("0.18"), ge=Decimal("0"))
    safeguards: SafeguardsConfig = Field(default_factory=SafeguardsConfig)


class ExchangeNetPosition(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    net_contracts: int = 0
    blended_avg_entry_usd: Decimal = Decimal("0")
    liquidation_price_usd: Decimal = Decimal("0")
    exchange_unrealized_pnl_inr: Decimal = Decimal("0")
    margin_used_inr: Decimal = Decimal("0")
    synced_at: datetime = Field(default_factory=utc_now)


class MarginStateInr(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    allocated_margin_inr: Decimal = Decimal("0")
    extra_margin_added_inr: Decimal = Decimal("0")
    used_margin_inr: Decimal = Decimal("0")
    bot_remaining_cap_inr: Decimal | None = None
    wallet_available_inr: Decimal = Decimal("0")
    funding_runway_days_est: int | None = None
    funds_exhausted: bool = False


class BotStatsInr(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    open_lots_count: int = 0
    open_contracts_total: int = 0
    total_buys_executed: int = 0
    total_sells_completed: int = 0
    net_realized_pnl_inr: Decimal = Decimal("0")
    total_fees_inr: Decimal = Decimal("0")
    total_gst_inr: Decimal = Decimal("0")
    total_funding_inr: Decimal = Decimal("0")
    price_improvement_saved_inr: Decimal = Decimal("0")


class GridOrderSlot(BaseModel):
    """One active rung in the bot's 5x5 Sliding Window Grid around Center C."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    rung_index: int  # 1..5 (1 closest to C, 5 furthest)
    side: OrderSide
    target_price_usd: Decimal
    size: int
    client_order_id: str | None = None
    exchange_order_id: str | None = None
    state: Literal["open", "queued_band", "pending"] = "open"


class BotDocument(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    bot_id: str
    user_id: str = DEFAULT_ADMIN_USER_ID
    name: str
    environment: EnvironmentProfile
    platform_region: str = "INDIA"
    symbol: str
    product_id: int
    contract_value: Decimal | None = None
    settling_asset: str = "INR"
    inr_conversion_rate: Decimal = Decimal("85")
    trend: Literal["long"] = "long"
    loss_stop_enabled: Literal[False] = False
    status: BotStatus = BotStatus.ARMED_FLAT
    ltp_source: Literal["AUTO_LIVE", "MANUAL_START_LTP"] = "AUTO_LIVE"
    initial_start_ltp_usd: Decimal
    trigger_start_price_usd: Decimal | None = None
    max_buy_price_usd: Decimal | None = None
    center_point_usd: Decimal
    next_buy_price_usd: Decimal | None = None
    next_sell_price_usd: Decimal | None = None
    active_buy_client_oid: str | None = None
    active_buy_exchange_oid: str | None = None
    active_buy_order_price_usd: Decimal | None = None
    active_sell_client_oid: str | None = None
    active_sell_exchange_oid: str | None = None
    active_sell_order_price_usd: Decimal | None = None
    active_sell_order_size: int = 0
    active_buy_orders: list[GridOrderSlot] = Field(default_factory=list)
    active_sell_orders: list[GridOrderSlot] = Field(default_factory=list)
    active_sell_trailing_peak_usd: Decimal | None = None
    order_nonce: int = 0
    last_buy_at: datetime | None = None
    recent_buy_timestamps: list[datetime] = Field(default_factory=list)
    cooldown_until: datetime | None = None
    last_safeguard_reason: str | None = None
    sequence_counter: int = 0
    exchange_net_position: ExchangeNetPosition = Field(default_factory=ExchangeNetPosition)
    strategy_config: StrategyConfig = Field(default_factory=StrategyConfig)
    margin_state_inr: MarginStateInr = Field(default_factory=MarginStateInr)
    stats_inr: BotStatsInr = Field(default_factory=BotStatsInr)
    last_observed_ltp_usd: Decimal | None = None
    last_best_bid_usd: Decimal | None = None
    last_best_ask_usd: Decimal | None = None
    last_reconciled_at: datetime = Field(default_factory=utc_now)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class PositionLot(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    lot_id: str
    bot_id: str
    user_id: str = DEFAULT_ADMIN_USER_ID
    sequence_no: int
    environment: EnvironmentProfile
    symbol: str
    product_id: int
    contract_value: Decimal
    center_before_entry_usd: Decimal
    is_adopted: bool = False
    entry_order_id: str | None = None
    entry_client_oid: str | None = None
    bid_at_entry: Decimal = Decimal("0")
    ask_at_entry: Decimal = Decimal("0")
    entry_price_usd: Decimal
    contracts: int
    remaining_contracts: int
    target_sell_price_usd: Decimal
    trailing_armed: bool = False
    trailing_peak_usd: Decimal | None = None
    exit_order_id: str | None = None
    exit_client_oid: str | None = None
    actual_exit_price_usd: Decimal | None = None
    entry_fee_inr: Decimal = Decimal("0")
    entry_gst_inr: Decimal = Decimal("0")
    accrued_funding_inr: Decimal = Decimal("0")
    exit_fee_inr: Decimal = Decimal("0")
    exit_gst_inr: Decimal = Decimal("0")
    net_realized_pnl_inr: Decimal = Decimal("0")
    chart_line: dict[str, Any] = Field(default_factory=dict)
    status: LotStatus = LotStatus.OPEN_ACTIVE
    opened_at: datetime = Field(default_factory=utc_now)
    closed_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)


class ExecutionPoint(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    event_id: str
    bot_id: str
    user_id: str = DEFAULT_ADMIN_USER_ID
    lot_id: str | None = None
    action: Literal[
        "ADD_LONG",
        "SUBTRACT_PROFIT",
        "STARTUP_CATCHUP",
        "RALLY_TRAIL",
        "ADOPTED_HOLDINGS",
        "EXTERNAL_SYNC",
        "REFRESH_RESET_GRID",
    ]
    contracts_delta: int = 0
    net_contracts_after: int = 0
    execution_price_usd: Decimal
    prev_center_usd: Decimal
    new_center_usd: Decimal
    next_buy_after_usd: Decimal | None = None
    next_sell_after_usd: Decimal | None = None
    net_pnl_inr: Decimal | None = None
    executed_at: datetime = Field(default_factory=utc_now)


class OrderRecord(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    client_order_id: str
    exchange_order_id: str | None = None
    bot_id: str
    user_id: str = DEFAULT_ADMIN_USER_ID
    lot_id: str | None = None
    environment: EnvironmentProfile
    symbol: str
    product_id: int
    side: OrderSide
    order_type: str = "limit_order"
    post_only: bool = False
    reduce_only: bool = False
    limit_price: Decimal | None = None
    size: int
    unfilled_size: int
    avg_fill_price: Decimal | None = None
    bid_at_submit: Decimal | None = None
    ask_at_submit: Decimal | None = None
    state: str = "pending"
    rejection_reason: str | None = None
    submitted_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class TradeFill(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    fill_id: str
    bot_id: str
    user_id: str = DEFAULT_ADMIN_USER_ID
    lot_id: str | None = None
    client_order_id: str | None = None
    exchange_order_id: str | None = None
    environment: EnvironmentProfile
    symbol: str
    side: OrderSide
    price_usd: Decimal
    size: int
    role: Literal["maker", "taker"] = "maker"
    fee_inr: Decimal = Decimal("0")
    gst_inr: Decimal = Decimal("0")
    executed_at: datetime = Field(default_factory=utc_now)


class SystemEvent(BaseModel):
    event_id: str
    user_id: str | None = None
    severity: Literal["INFO", "WARN", "CRITICAL"] = "INFO"
    category: str
    bot_id: str | None = None
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
