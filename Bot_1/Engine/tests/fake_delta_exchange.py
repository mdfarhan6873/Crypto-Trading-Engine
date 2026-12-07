"""Test-only in-memory Delta Exchange mock adapter implementing ExchangeAdapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from app.models.domain import L2OrderBook, MarketQuote, OrderBookLevel, ProductSpec
from app.utils.decimal_math import DEFAULT_GST_RATE, DEFAULT_INR_RATE, ZERO, decimal_str


@dataclass
class MockOrder:
    order_id: str
    client_order_id: str
    product_id: int
    symbol: str
    side: str
    size: int
    unfilled_size: int
    limit_price: Decimal
    post_only: bool
    reduce_only: bool
    order_type: str = "limit_order"
    state: str = "open"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class FakeDeltaExchangeAdapter:
    """
    Lightweight test double mirroring Delta Exchange India's single aggregated position per symbol,
    INR wallet balance, Maker/Taker fees + 18% GST, post_only checks, market closes, and reduce_only caps.
    """

    def __init__(
        self,
        initial_wallet_inr: Decimal = Decimal("250000"),
        inr_rate: Decimal = DEFAULT_INR_RATE,
        public_rest_fallback: Any = None,
    ) -> None:
        self.wallet_total_inr = initial_wallet_inr
        self.wallet_available_inr = initial_wallet_inr
        self.inr_rate = inr_rate
        self.public_rest_fallback = public_rest_fallback

        self.products: dict[int, ProductSpec] = {
            27: ProductSpec(
                product_id=27,
                symbol="BTCUSD",
                tick_size=Decimal("0.5"),
                contract_value=Decimal("0.001"),
            ),
            3136: ProductSpec(
                product_id=3136,
                symbol="ETHUSD",
                tick_size=Decimal("0.05"),
                contract_value=Decimal("0.01"),
            ),
            19553: ProductSpec(
                product_id=19553,
                symbol="SOLUSD",
                tick_size=Decimal("0.01"),
                contract_value=Decimal("0.1"),
            ),
        }
        self.quotes: dict[str, MarketQuote] = {}
        self.leverage_by_product: dict[int, int] = {}
        self.server_time_offset_sec: int = 0
        self.rate_limit_remaining: int | None = None
        self.rate_limit_reset: int | None = None
        self.positions: dict[int, dict[str, Any]] = {}
        self.open_orders: dict[str, MockOrder] = {}
        self.fills: list[dict[str, Any]] = []

    async def close(self) -> None:
        return None

    def update_market_quote(self, quote: MarketQuote) -> list[dict[str, Any]]:
        """Update simulated ticker and immediately match any resting orders crossed by Bid/Ask."""
        self.quotes[quote.symbol] = quote
        product = next((p for p in self.products.values() if p.symbol == quote.symbol), None)
        if product is None:
            return []

        matched_fills: list[dict[str, Any]] = []
        for oid in list(self.open_orders.keys()):
            order = self.open_orders.get(oid)
            if not order or order.product_id != product.product_id or order.state != "open":
                continue

            if order.side == "buy" and quote.best_ask <= order.limit_price:
                fill = self._execute_fill(order, order.limit_price, role="maker", product=product)
                if fill:
                    matched_fills.append(fill)
            elif order.side == "sell" and quote.best_bid >= order.limit_price:
                fill = self._execute_fill(order, order.limit_price, role="maker", product=product)
                if fill:
                    matched_fills.append(fill)

        return matched_fills

    async def get_products(self, use_cdn: bool = True) -> list[ProductSpec]:
        if self.public_rest_fallback is not None:
            try:
                live = await self.public_rest_fallback.get_products(use_cdn=use_cdn)
                for p in live:
                    self.products[p.product_id] = p
            except Exception:
                pass
        return list(self.products.values())

    async def get_ticker(self, symbol: str, use_cdn: bool = True) -> MarketQuote:
        if symbol in self.quotes:
            return self.quotes[symbol]
        if self.public_rest_fallback is not None:
            q = await self.public_rest_fallback.get_ticker(symbol, use_cdn=use_cdn)
            self.quotes[symbol] = q
            return q
        raise ValueError(f"No quote available for {symbol}")

    async def get_l2_orderbook(self, symbol: str) -> L2OrderBook:
        q = await self.get_ticker(symbol)
        return L2OrderBook(
            symbol=symbol,
            bids=[OrderBookLevel(price=q.best_bid, size=Decimal("100"))],
            asks=[OrderBookLevel(price=q.best_ask, size=Decimal("100"))],
            ts=q.ts,
        )

    async def get_candles(self, symbol: str, resolution: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        if self.public_rest_fallback is not None:
            return await self.public_rest_fallback.get_candles(symbol, resolution, start_ts, end_ts)
        return []

    async def get_profile(self) -> dict[str, Any]:
        return {"id": "mock_live", "margin_mode": "isolated", "settling_asset": "INR"}

    async def get_wallet_balance_inr(self) -> tuple[Decimal, Decimal]:
        locked_buy_margin = ZERO
        for o in self.open_orders.values():
            if o.state == "open" and o.side == "buy" and o.unfilled_size > 0:
                prod = self.products.get(o.product_id)
                if prod is not None:
                    lev = self.leverage_by_product.get(o.product_id, 1)
                    notional_inr = o.limit_price * Decimal(o.unfilled_size) * prod.contract_value * self.inr_rate
                    req_margin = (notional_inr / Decimal(max(1, lev))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    locked_buy_margin += req_margin
        return max(ZERO, self.wallet_available_inr - locked_buy_margin), self.wallet_total_inr

    async def get_positions(self, product_id: int | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid, pos in self.positions.items():
            if product_id is not None and pid != product_id:
                continue
            if pos["size"] != 0:
                out.append(
                    {
                        "product_id": pid,
                        "size": pos["size"],
                        "entry_price": decimal_str(pos["entry_price"]),
                        "margin": decimal_str(pos["margin_inr"]),
                    }
                )
        return out

    async def get_position(self, product_id: int) -> dict[str, Any] | None:
        pos = self.positions.get(product_id)
        if not pos or pos["size"] == 0:
            return None
        return {
            "product_id": product_id,
            "size": pos["size"],
            "entry_price": decimal_str(pos["entry_price"]),
            "margin": decimal_str(pos["margin_inr"]),
        }

    async def get_open_orders(self, product_id: int | None = None) -> list[dict[str, Any]]:
        return [
            {
                "id": o.order_id,
                "client_order_id": o.client_order_id,
                "product_id": o.product_id,
                "product_symbol": o.symbol,
                "side": o.side,
                "size": o.size,
                "unfilled_size": o.unfilled_size,
                "limit_price": decimal_str(o.limit_price),
                "reduce_only": o.reduce_only,
                "state": o.state,
            }
            for o in self.open_orders.values()
            if (product_id is None or o.product_id == product_id) and o.state == "open"
        ]

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        for o in self.open_orders.values():
            if o.client_order_id == client_order_id:
                return {
                    "id": o.order_id,
                    "client_order_id": o.client_order_id,
                    "state": o.state,
                    "limit_price": decimal_str(o.limit_price),
                    "size": o.size,
                    "unfilled_size": o.unfilled_size,
                }
        return None

    @staticmethod
    def _within_window(ts_val: Any, start_time_us: int | None, end_time_us: int | None) -> bool:
        if start_time_us is None and end_time_us is None:
            return True
        if isinstance(ts_val, datetime):
            dt = ts_val
        else:
            try:
                dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
            except Exception:
                return True
        ts_us = int(dt.timestamp() * 1_000_000)
        if start_time_us is not None and ts_us < start_time_us:
            return False
        if end_time_us is not None and ts_us > end_time_us:
            return False
        return True

    async def get_fills(
        self,
        product_id: int | None = None,
        page_size: int = 50,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]:
        items = [
            f
            for f in self.fills
            if (product_id is None or f["product_id"] == product_id)
            and self._within_window(f.get("ts"), start_time_us, end_time_us)
        ]
        return items[-page_size:]

    async def get_orders_history(
        self,
        product_id: int | None = None,
        page_size: int = 100,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for o in self.open_orders.values():
            if o.state == "open":
                continue
            if product_id is not None and o.product_id != product_id:
                continue
            if not self._within_window(o.created_at, start_time_us, end_time_us):
                continue
            rows.append(
                {
                    "id": o.order_id,
                    "client_order_id": o.client_order_id,
                    "product_id": o.product_id,
                    "product_symbol": o.symbol,
                    "side": o.side,
                    "order_type": o.order_type,
                    "size": o.size,
                    "unfilled_size": o.unfilled_size,
                    "limit_price": decimal_str(o.limit_price),
                    "average_fill_price": decimal_str(o.limit_price) if o.state == "closed" else None,
                    "state": o.state,
                    "reduce_only": o.reduce_only,
                    "post_only": o.post_only,
                    "created_at": o.created_at.isoformat(),
                    "updated_at": o.created_at.isoformat(),
                }
            )
        return list(reversed(rows[-page_size:]))

    async def set_leverage(self, product_id: int, leverage: int) -> dict[str, Any]:
        self.leverage_by_product[product_id] = leverage
        return {"product_id": product_id, "leverage": str(leverage)}

    async def change_margin(self, product_id: int, delta_inr: Decimal) -> dict[str, Any]:
        if delta_inr > self.wallet_available_inr:
            raise ValueError("Insufficient available INR in wallet to add margin.")
        self.wallet_available_inr -= delta_inr
        pos = self.positions.setdefault(product_id, {"size": 0, "entry_price": ZERO, "margin_inr": ZERO})
        pos["margin_inr"] += delta_inr
        return {"product_id": product_id, "margin": decimal_str(pos["margin_inr"])}

    async def place_order(
        self,
        product_id: int,
        size: int,
        side: str,
        limit_price: Decimal,
        client_order_id: str,
        post_only: bool = False,
        reduce_only: bool = False,
        order_type: str = "limit_order",
    ) -> dict[str, Any]:
        product = self.products[product_id]
        quote = self.quotes.get(product.symbol)

        if reduce_only and side == "sell":
            pos = self.positions.get(product_id, {"size": 0})
            if pos["size"] <= 0:
                raise ValueError("reduce_only sell rejected: no open long position.")
            open_reduce_qty = sum(
                o.unfilled_size
                for o in self.open_orders.values()
                if o.product_id == product_id and o.side == "sell" and o.reduce_only and o.state == "open"
            )
            if open_reduce_qty + size > pos["size"]:
                raise ValueError("reduce_only sell rejected: exceeds net long position size.")

        if post_only and quote is not None and order_type == "limit_order":
            if side == "buy" and limit_price >= quote.best_ask:
                raise ValueError("post_only_rejected: buy limit crosses best_ask")
            if side == "sell" and limit_price <= quote.best_bid:
                raise ValueError("post_only_rejected: sell limit crosses best_bid")

        oid = f"mock_ord_{uuid4().hex[:10]}"
        order = MockOrder(
            order_id=oid,
            client_order_id=client_order_id,
            product_id=product_id,
            symbol=product.symbol,
            side=side,
            size=size,
            unfilled_size=size,
            limit_price=limit_price,
            post_only=post_only if order_type == "limit_order" else False,
            reduce_only=reduce_only,
            order_type=order_type,
        )
        self.open_orders[oid] = order

        fill_event: dict[str, Any] | None = None
        if order_type == "market_order":
            exec_px = (
                quote.best_ask if (quote and side == "buy") else (quote.best_bid if quote else limit_price)
            )
            fill_event = self._execute_fill(order, exec_px, role="taker", product=product)
        elif quote is not None:
            if side == "buy" and quote.best_ask <= limit_price:
                fill_event = self._execute_fill(order, quote.best_ask, role="taker", product=product)
            elif side == "sell" and quote.best_bid >= limit_price:
                fill_event = self._execute_fill(order, quote.best_bid, role="taker", product=product)

        return {
            "id": oid,
            "client_order_id": client_order_id,
            "product_id": product_id,
            "side": side,
            "size": size,
            "order_type": order_type,
            "limit_price": decimal_str(limit_price),
            "state": order.state,
            "immediate_fill": fill_event,
        }

    async def edit_order(self, order_id: str, product_id: int, limit_price: Decimal, size: int) -> dict[str, Any]:
        order = self.open_orders.get(order_id)
        if not order or order.state != "open":
            raise ValueError(f"Order {order_id} is not open.")
        order.limit_price = limit_price
        order.size = size
        order.unfilled_size = size
        return {"id": order.order_id, "limit_price": decimal_str(limit_price), "state": order.state}

    async def cancel_order(self, order_id: str, product_id: int) -> dict[str, Any]:
        order = self.open_orders.get(order_id)
        if order and order.state == "open":
            order.state = "cancelled"
        return {"id": order_id, "state": "cancelled"}

    async def cancel_all_orders(self, product_id: int) -> dict[str, Any]:
        count = 0
        for o in self.open_orders.values():
            if o.product_id == product_id and o.state == "open":
                o.state = "cancelled"
                count += 1
        return {"cancelled": count}

    def _execute_fill(self, order: MockOrder, fill_price: Decimal, role: str, product: ProductSpec) -> dict[str, Any] | None:
        lev = self.leverage_by_product.get(product.product_id, 1)
        notional_inr = fill_price * Decimal(order.unfilled_size) * product.contract_value * self.inr_rate
        fee_rate = product.maker_commission_rate if role == "maker" else product.taker_commission_rate
        base_fee_inr = (notional_inr * fee_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        gst_inr = (base_fee_inr * DEFAULT_GST_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        req_margin_inr = (notional_inr / Decimal(max(1, lev))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        pos = self.positions.setdefault(
            product.product_id, {"size": 0, "entry_price": ZERO, "margin_inr": ZERO}
        )

        if order.side == "buy":
            if self.wallet_available_inr < (req_margin_inr + base_fee_inr + gst_inr):
                order.state = "cancelled"
                return None
            self.wallet_available_inr -= req_margin_inr + base_fee_inr + gst_inr
            self.wallet_total_inr -= base_fee_inr + gst_inr
            prev_qty = pos["size"]
            new_qty = prev_qty + order.unfilled_size
            blended = ((pos["entry_price"] * Decimal(prev_qty)) + (fill_price * Decimal(order.unfilled_size))) / Decimal(new_qty)
            pos["size"] = new_qty
            pos["entry_price"] = blended
            pos["margin_inr"] += req_margin_inr
        else:
            sell_qty = min(order.unfilled_size, pos["size"])
            if sell_qty <= 0:
                order.state = "cancelled"
                return None
            ratio = Decimal(sell_qty) / Decimal(pos["size"])
            released_margin = (pos["margin_inr"] * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            realized_gross_inr = ((fill_price - pos["entry_price"]) * Decimal(sell_qty) * product.contract_value * self.inr_rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            pos["size"] -= sell_qty
            pos["margin_inr"] -= released_margin
            if pos["size"] == 0:
                pos["entry_price"] = ZERO
                pos["margin_inr"] = ZERO
            self.wallet_available_inr += released_margin + realized_gross_inr - (base_fee_inr + gst_inr)
            self.wallet_total_inr += realized_gross_inr - (base_fee_inr + gst_inr)

        qty_filled = order.unfilled_size
        order.unfilled_size = 0
        order.state = "closed"

        fill_doc = {
            "fill_id": f"mock_fill_{uuid4().hex[:10]}",
            "order_id": order.order_id,
            "client_order_id": order.client_order_id,
            "product_id": product.product_id,
            "symbol": product.symbol,
            "side": order.side,
            "price": decimal_str(fill_price),
            "size": qty_filled,
            "role": role,
            "fee_inr": decimal_str(base_fee_inr),
            "gst_inr": decimal_str(gst_inr),
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self.fills.append(fill_doc)
        return fill_doc
