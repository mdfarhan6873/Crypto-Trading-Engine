"""Exact Decimal arithmetic, tick/contract quantization, and INR fee/TP formulas."""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
TEN_THOUSAND = Decimal("10000")
DEFAULT_INR_RATE = Decimal("85")
DEFAULT_MAKER_FEE = Decimal("0.0002")
DEFAULT_TAKER_FEE = Decimal("0.0005")
DEFAULT_GST_RATE = Decimal("0.18")
DEFAULT_MMR = Decimal("0.0025")


def to_decimal(value: Any, default: Decimal = ZERO) -> Decimal:
    """Convert int, float, str, Decimal128, or Decimal cleanly into Decimal."""
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    # Support bson.decimal128.Decimal128 without hard-requiring bson at import time
    if hasattr(value, "to_decimal"):
        return value.to_decimal()
    text = str(value).strip()
    if not text:
        return default
    return Decimal(text)


def decimal_str(value: Decimal | None) -> str | None:
    """Serialize Decimal cleanly without scientific notation trailing artifacts."""
    if value is None:
        return None
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def floor_to_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Round price DOWN to exact multiple of exchange tick_size (safe for buy limits)."""
    if tick_size <= ZERO:
        raise ValueError("tick_size must be positive")
    steps = (price / tick_size).to_integral_value(rounding=ROUND_DOWN)
    return steps * tick_size


def ceil_to_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Round price UP to exact multiple of exchange tick_size (protects min profit %)."""
    if tick_size <= ZERO:
        raise ValueError("tick_size must be positive")
    steps = (price / tick_size).to_integral_value(rounding=ROUND_CEILING)
    return steps * tick_size


def effective_fee_rate(base_rate: Decimal, gst_rate: Decimal = DEFAULT_GST_RATE) -> Decimal:
    """Compute effective exchange fee rate including 18% GST."""
    return base_rate * (ONE + gst_rate)


def calc_order_contracts(
    order_size_mode: str,
    order_size_value: Decimal,
    price_usd: Decimal,
    contract_value: Decimal,
    inr_rate: Decimal = DEFAULT_INR_RATE,
    leverage: int = 1,
) -> int:
    """Convert user-configured lot size into positive integer Delta contracts."""
    if order_size_value <= ZERO:
        return 1
    mode = order_size_mode.upper()
    if mode == "CONTRACTS":
        return max(1, int(order_size_value.to_integral_value(rounding=ROUND_DOWN)))
    if mode == "BASE_COIN":
        contracts = (order_size_value / contract_value).to_integral_value(rounding=ROUND_DOWN)
        return max(1, int(contracts))
    if mode == "USD_NOTIONAL":
        notional_per_contract = price_usd * contract_value
        if notional_per_contract <= ZERO:
            return 1
        contracts = (order_size_value / notional_per_contract).to_integral_value(rounding=ROUND_DOWN)
        return max(1, int(contracts))
    if mode == "INR_MARGIN_PER_STEP":
        # Convert INR margin per dip -> USD notional at chosen leverage
        usd_notional = (order_size_value / inr_rate) * Decimal(max(1, leverage))
        notional_per_contract = price_usd * contract_value
        if notional_per_contract <= ZERO:
            return 1
        contracts = (usd_notional / notional_per_contract).to_integral_value(rounding=ROUND_DOWN)
        return max(1, int(contracts))
    raise ValueError(f"Unsupported order_size_mode: {order_size_mode}")


def calc_slot_margin_inr(
    price_usd: Decimal,
    contracts: int,
    contract_value: Decimal,
    leverage: int,
    inr_rate: Decimal,
    taker_fee_rate: Decimal = DEFAULT_TAKER_FEE,
    gst_rate: Decimal = DEFAULT_GST_RATE,
) -> Decimal:
    """Conservative INR margin + worst-case round-trip fee+GST buffer for 1 batch."""
    notional_usd = price_usd * Decimal(contracts) * contract_value
    init_margin_usd = notional_usd / Decimal(max(1, leverage))
    # Reserve entry+exit fee buffer using taker+GST as conservative worst case
    fee_buffer_usd = notional_usd * effective_fee_rate(taker_fee_rate, gst_rate) * Decimal("2")
    total_inr = (init_margin_usd + fee_buffer_usd) * inr_rate
    return total_inr.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def calc_target_sell_price(
    entry_price_usd: Decimal,
    sell_profit_pct: Decimal,
    tick_size: Decimal,
    contract_value: Decimal,
    contracts: int,
    entry_fee_inr: Decimal = ZERO,
    entry_gst_inr: Decimal = ZERO,
    accrued_funding_inr: Decimal = ZERO,
    inr_rate: Decimal = DEFAULT_INR_RATE,
    exit_maker_rate: Decimal = DEFAULT_MAKER_FEE,
    gst_rate: Decimal = DEFAULT_GST_RATE,
    tp_mode: str = "NET_AFTER_FEES_GST_FUNDING",
) -> Decimal:
    """Calculate profit-only sell price above entry_price_usd, rounded UP to tick_size."""
    if tp_mode == "STRICT_GROSS_PCT":
        raw = entry_price_usd * (ONE + sell_profit_pct)
        return ceil_to_tick(raw, tick_size)

    base_qty = Decimal(max(1, contracts)) * contract_value
    entry_costs_usd = (entry_fee_inr + entry_gst_inr + max(ZERO, accrued_funding_inr)) / inr_rate
    r_exit_eff = effective_fee_rate(exit_maker_rate, gst_rate)
    if r_exit_eff >= ONE:
        raise ValueError("Effective exit fee rate must be < 1")

    raw = (entry_price_usd * (ONE + sell_profit_pct) + (entry_costs_usd / base_qty)) / (ONE - r_exit_eff)
    # Hard invariant: never below entry_price_usd + 1 tick
    return max(entry_price_usd + tick_size, ceil_to_tick(raw, tick_size))


def calc_lot_net_pnl_inr(
    entry_price_usd: Decimal,
    exit_price_usd: Decimal,
    contracts: int,
    contract_value: Decimal,
    inr_rate: Decimal,
    entry_fee_inr: Decimal,
    entry_gst_inr: Decimal,
    exit_fee_inr: Decimal,
    exit_gst_inr: Decimal,
    accrued_funding_inr: Decimal,
) -> tuple[Decimal, Decimal]:
    """Return (gross_pnl_inr, net_pnl_inr) for a closed Virtual Lot."""
    gross_usd = (exit_price_usd - entry_price_usd) * Decimal(contracts) * contract_value
    gross_inr = (gross_usd * inr_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_costs = entry_fee_inr + entry_gst_inr + exit_fee_inr + exit_gst_inr + accrued_funding_inr
    net_inr = (gross_inr - total_costs).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return gross_inr, net_inr


def calc_estimated_liquidation_price(
    blended_avg_entry_usd: Decimal,
    leverage: int,
    extra_wallet_buffer_inr: Decimal = ZERO,
    total_contracts: int = 0,
    contract_value: Decimal = Decimal("0.001"),
    inr_rate: Decimal = DEFAULT_INR_RATE,
    mmr: Decimal = DEFAULT_MMR,
) -> Decimal:
    """Estimate Long liquidation price factoring in leverage and optional wallet buffer."""
    if blended_avg_entry_usd <= ZERO or total_contracts <= 0:
        return ZERO
    lev = Decimal(max(1, leverage))
    base_qty = Decimal(total_contracts) * contract_value
    extra_usd_per_coin = (extra_wallet_buffer_inr / inr_rate) / base_qty if base_qty > ZERO else ZERO
    # Equity per unit at entry = entry/lev + extra_usd_per_coin; Liq when Equity = MMR * P_liq
    numerator = blended_avg_entry_usd * (ONE - (ONE / lev)) - extra_usd_per_coin
    denominator = ONE - mmr
    if denominator <= ZERO:
        return ZERO
    liq = numerator / denominator
    return max(ZERO, liq.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def effective_min_open_gap_pct(buy_dip_pct: Decimal, configured_gap_pct: Decimal) -> Decimal:
    """Keep anti-clustering strictly narrower than buy_dip_pct so valid dip steps are never skipped."""
    if configured_gap_pct <= ZERO:
        return ZERO
    return min(configured_gap_pct, buy_dip_pct * Decimal("0.6"))


def extract_fill_fee_gst_inr(
    fill: dict[str, Any],
    inr_rate: Decimal = DEFAULT_INR_RATE,
    gst_rate: Decimal = DEFAULT_GST_RATE,
) -> tuple[Decimal, Decimal]:
    """Normalize Delta India Exchange (USD/INR commission incl. 18% GST) fill fees cleanly."""
    if "fee_inr" in fill and fill.get("fee_inr") is not None:
        return to_decimal(fill.get("fee_inr")), to_decimal(fill.get("gst_inr"))

    meta = fill.get("meta_data") if isinstance(fill.get("meta_data"), dict) else {}
    raw_comm = to_decimal(fill.get("commission") or meta.get("total_commission_in_settling_asset"))
    if raw_comm <= ZERO:
        return ZERO, ZERO

    settling = str(fill.get("settling_asset_symbol") or "").upper()
    comm_inr = raw_comm if settling == "INR" else (raw_comm * inr_rate)
    if "gst_inr" in fill and fill.get("gst_inr") is not None:
        return comm_inr.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), to_decimal(fill.get("gst_inr"))

    # Delta India's `commission` field already includes 18% GST (`notional * rate * 1.18`)
    base_fee = (comm_inr / (ONE + gst_rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gst_part = max(ZERO, (comm_inr - base_fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return base_fee, gst_part


def parse_delta_quote(data: dict[str, Any], fallback_symbol: str = "") -> dict[str, Any]:
    """Parse Delta Exchange REST/WS ticker dict into MarketQuote kwargs (converting funding % -> ratio)."""
    quotes = data.get("quotes") or {}
    ltp = to_decimal(data.get("close") or data.get("last_price") or data.get("mark_price"))
    mark = to_decimal(data.get("mark_price"), ltp)
    spot = to_decimal(data.get("spot_price"), ltp)
    best_bid = to_decimal(quotes.get("best_bid") or data.get("best_bid"), ltp)
    best_ask = to_decimal(quotes.get("best_ask") or data.get("best_ask"), ltp)
    # Delta REST & WS emit `funding_rate` in percent units (e.g. "0.01" = 0.01% = 0.0001 ratio)
    raw_funding = to_decimal(data.get("funding_rate"), ZERO)
    return {
        "symbol": str(data.get("symbol") or fallback_symbol),
        "ltp": ltp,
        "mark_price": mark,
        "spot_price": spot,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "funding_rate_8h": raw_funding / HUNDRED,
    }


def extract_delta_book_levels(raw_levels: Any, limit: int = 10) -> list[tuple[Decimal, Decimal]]:
    """Extract (price, size) tuples from either REST ('price') or WS ('limit_price') or list frames."""
    out: list[tuple[Decimal, Decimal]] = []
    for lvl in (raw_levels or [])[:limit]:
        if isinstance(lvl, list) and len(lvl) >= 2:
            px, sz = to_decimal(lvl[0]), to_decimal(lvl[1])
        elif isinstance(lvl, dict):
            px = to_decimal(lvl.get("limit_price") or lvl.get("price"))
            sz = to_decimal(lvl.get("size"))
        else:
            continue
        if px > ZERO:
            out.append((px, sz))
    return out


def effective_market_price(quote: Any, tick_size: Decimal | None = None) -> Decimal:
    """
    Resolve the true live reference price for Refresh/re-centering:
    prefers `ltp` when inside live `[best_bid, best_ask]`, or snaps stale off-book
    `last_price`/`close` prints on thinner pairs (e.g. POLUSD) to live `mark_price`/mid-book.
    """
    if quote is None:
        return ZERO
    if isinstance(quote, dict):
        ltp = to_decimal(quote.get("ltp") or quote.get("close") or quote.get("last_price"))
        mark = to_decimal(quote.get("mark_price"), ltp)
        bid = to_decimal(quote.get("best_bid"))
        ask = to_decimal(quote.get("best_ask"))
    else:
        ltp = to_decimal(getattr(quote, "ltp", ZERO))
        mark = to_decimal(getattr(quote, "mark_price", ltp), ltp)
        bid = to_decimal(getattr(quote, "best_bid", ZERO))
        ask = to_decimal(getattr(quote, "best_ask", ZERO))

    if bid > ZERO and ask >= bid and ask > ZERO:
        mid = (bid + ask) / Decimal("2")
        if ltp <= ZERO or ltp < bid or ltp > ask:
            ref = mark if (bid <= mark <= ask) else mid
        else:
            ref = ltp
    else:
        ref = ltp if ltp > ZERO else mark

    if ref > ZERO and tick_size is not None and tick_size > ZERO:
        rounded = (ref / tick_size).to_integral_value(rounding=ROUND_HALF_UP) * tick_size
        return max(tick_size, rounded)
    return ref
