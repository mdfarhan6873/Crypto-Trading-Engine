"""Exchange adapter protocol and shared market-data contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Protocol

from app.models.domain import L2OrderBook, MarketQuote, ProductSpec


class ExchangeAdapter(Protocol):
    """Unified Live exchange interface implemented by DeltaRestAdapter."""

    async def get_products(self) -> list[ProductSpec]: ...

    async def get_ticker(self, symbol: str) -> MarketQuote: ...

    async def get_l2_orderbook(self, symbol: str) -> L2OrderBook: ...

    async def get_candles(self, symbol: str, resolution: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]: ...

    async def get_profile(self) -> dict[str, Any]: ...

    async def get_wallet_balance_inr(self) -> tuple[Decimal, Decimal]:
        """Return (available_inr, total_equity_inr)."""
        ...

    async def get_positions(self, product_id: int | None = None) -> list[dict[str, Any]]: ...

    async def get_position(self, product_id: int) -> dict[str, Any] | None: ...

    async def get_open_orders(self, product_id: int | None = None) -> list[dict[str, Any]]: ...

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...

    async def get_fills(
        self,
        product_id: int | None = None,
        page_size: int = 50,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_orders_history(
        self,
        product_id: int | None = None,
        page_size: int = 100,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]: ...

    async def set_leverage(self, product_id: int, leverage: int) -> dict[str, Any]: ...

    async def change_margin(self, product_id: int, delta_inr: Decimal) -> dict[str, Any]: ...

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
    ) -> dict[str, Any]: ...

    async def edit_order(
        self,
        order_id: str,
        product_id: int,
        limit_price: Decimal,
        size: int,
    ) -> dict[str, Any]: ...

    async def cancel_order(self, order_id: str, product_id: int) -> dict[str, Any]: ...

    async def cancel_all_orders(self, product_id: int) -> dict[str, Any]: ...
