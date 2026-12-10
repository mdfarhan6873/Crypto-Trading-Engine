"""Multiplexed Dual WebSocket Manager for Delta India Public & Private streams."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import websockets

from app.models.domain import L2OrderBook, MarketQuote, OrderBookLevel
from app.utils.decimal_math import ZERO, extract_delta_book_levels, parse_delta_quote
from app.utils.logging import AuditRingBuffer

logger = logging.getLogger(__name__)


class DeltaWebSocketManager:
    """
    Maintains separate Public (v2/ticker, l2_orderbook) and Private (orders, user_trades, positions)
    WebSocket connections with dynamic symbol multiplexing and exponential backoff reconnects.
    """

    def __init__(
        self,
        ws_public_url: str,
        ws_private_url: str = "",
        api_key: str = "",
        api_secret: str = "",
        on_quote: Callable[[MarketQuote], Awaitable[None]] | None = None,
        on_orderbook: Callable[[L2OrderBook], Awaitable[None]] | None = None,
        on_private_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        on_reconnect: Callable[[], Awaitable[None]] | None = None,
        time_offset_fn: Callable[[], int] | None = None,
        audit_buffer: AuditRingBuffer | None = None,
    ) -> None:
        self.ws_public_url = ws_public_url
        self.ws_private_url = ws_private_url
        self.api_key = api_key
        self.api_secret = api_secret
        self.on_quote = on_quote
        self.on_orderbook = on_orderbook
        self.on_private_event = on_private_event
        self.on_reconnect = on_reconnect
        self.time_offset_fn = time_offset_fn
        self.audit_buffer = audit_buffer or AuditRingBuffer(maxlen=50)

        self.subscribed_symbols: set[str] = {"BTCUSD", "ETHUSD"}
        self.public_connected: bool = False
        self.private_connected: bool = False
        self.last_public_msg_at: datetime | None = None
        self.last_private_msg_at: datetime | None = None
        self.last_error: str | None = None

        self._running = False
        self._public_ws: Any = None
        self._private_ws: Any = None
        self._private_first_connect: bool = True
        self._private_subscribed: bool = False
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.ws_public_url:
            self._tasks.append(asyncio.create_task(self._run_public_loop(), name="delta_ws_public"))
        if self.ws_private_url and self.api_key and self.api_secret:
            self._tasks.append(asyncio.create_task(self._run_private_loop(), name="delta_ws_private"))

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.public_connected = False
        self.private_connected = False

    async def ensure_symbol_subscribed(self, symbol: str) -> None:
        if symbol in self.subscribed_symbols:
            return
        self.subscribed_symbols.add(symbol)
        if self._public_ws is not None and self.public_connected:
            try:
                await self._send_public_subscribe(self._public_ws, [symbol])
            except Exception as exc:
                logger.warning("Dynamic subscribe failed for %s (will re-subscribe on reconnect): %s", symbol, exc)

    async def _send_public_subscribe(self, ws: Any, symbols: list[str]) -> None:
        payload = {
            "type": "subscribe",
            "payload": {
                "channels": [
                    {"name": "v2/ticker", "symbols": symbols},
                    {"name": "l2_orderbook", "symbols": symbols},
                ]
            },
        }
        await ws.send(json.dumps(payload))

    async def _run_public_loop(self) -> None:
        backoff = 1.0
        first_connect = True
        while self._running:
            try:
                async with websockets.connect(self.ws_public_url, ping_interval=15, ping_timeout=10) as ws:
                    self._public_ws = ws
                    self.public_connected = True
                    self.last_error = None
                    backoff = 1.0
                    await self._send_public_subscribe(ws, sorted(self.subscribed_symbols))
                    if not first_connect and self.on_reconnect is not None:
                        try:
                            await self.on_reconnect()
                        except Exception as exc:
                            logger.warning("Public WS reconnect hook failed: %s", exc)
                    first_connect = False
                    async for raw in ws:
                        self.last_public_msg_at = datetime.now(timezone.utc)
                        try:
                            await self._handle_public_message(raw)
                        except Exception as exc:
                            self.last_error = f"Public WS frame handler: {exc}"
                            logger.warning("Error handling public WS message: %s", exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.public_connected = False
                self._public_ws = None
                self.last_error = f"Public WS: {exc}"
                logger.warning("Public WS disconnected: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)

    async def _send_private_subscribe(self, ws: Any) -> None:
        """Subscribe to private order/fill/position channels ONLY after key-auth succeeds."""
        await ws.send(
            json.dumps(
                {
                    "type": "subscribe",
                    "payload": {
                        "channels": [
                            {"name": "orders", "symbols": ["all"]},
                            {"name": "user_trades", "symbols": ["all"]},
                            {"name": "positions", "symbols": ["all"]},
                        ]
                    },
                }
            )
        )
        self._private_subscribed = True

    async def _run_private_loop(self) -> None:
        backoff = 1.0
        self._private_first_connect = True
        while self._running:
            try:
                async with websockets.connect(self.ws_private_url, ping_interval=15, ping_timeout=10) as ws:
                    self._private_ws = ws
                    self._private_subscribed = False
                    offset = self.time_offset_fn() if self.time_offset_fn is not None else 0
                    ts = str(int(time.time() + offset))
                    sig = hmac.new(
                        self.api_secret.encode("utf-8"),
                        f"GET{ts}/live".encode("utf-8"),
                        hashlib.sha256,
                    ).hexdigest()
                    # Per Delta Exchange WS spec, send key-auth FIRST and subscribe ONLY after key-auth succeeds
                    await ws.send(
                        json.dumps(
                            {
                                "type": "key-auth",
                                "payload": {"api-key": self.api_key, "signature": sig, "timestamp": ts},
                            }
                        )
                    )
                    backoff = 1.0

                    async for raw in ws:
                        self.last_private_msg_at = datetime.now(timezone.utc)
                        try:
                            should_close = await self._handle_private_message(raw)
                            if should_close:
                                break
                        except Exception as exc:
                            self.last_error = f"Private WS frame handler: {exc}"
                            logger.warning("Error handling private WS message: %s", exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.private_connected = False
                self._private_subscribed = False
                self._private_ws = None
                self.last_error = f"Private WS: {exc}"
                logger.warning("Private WS disconnected: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            self.private_connected = False
            self._private_subscribed = False
            self._private_ws = None
            if self._running:
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)

    async def _handle_public_message(self, raw: str) -> None:
        data = json.loads(raw)
        msg_type = data.get("type", "")
        if msg_type == "error":
            self.last_error = f"WS error: {data.get('message') or data}"
            logger.warning("Delta public WS error payload: %s", data)
            return

        symbol = data.get("symbol")
        if not symbol:
            return

        if msg_type == "v2/ticker":
            parsed = parse_delta_quote(data, fallback_symbol=symbol)
            if parsed["ltp"] <= ZERO:
                return
            quote = MarketQuote(**parsed)
            if self.on_quote is not None:
                await self.on_quote(quote)
        elif msg_type in {"l2_orderbook", "ob_l2", "ob_l1"}:
            bid_pairs = extract_delta_book_levels(data.get("buy") or data.get("bids"))
            ask_pairs = extract_delta_book_levels(data.get("sell") or data.get("asks"))
            bids = [OrderBookLevel(price=px, size=sz) for px, sz in bid_pairs]
            asks = [OrderBookLevel(price=px, size=sz) for px, sz in ask_pairs]
            book = L2OrderBook(symbol=symbol, bids=bids, asks=asks)
            if self.on_orderbook is not None:
                await self.on_orderbook(book)

    async def _handle_private_message(self, raw: str) -> bool:
        data = json.loads(raw)
        msg_type = str(data.get("type", "")).lower()
        payload = data.get("payload")
        payload_status = str(payload.get("status", "")).lower() if isinstance(payload, dict) else ""
        top_status = str(data.get("status", "")).lower()

        # Detect channel-level subscription errors (e.g. "Unauthorized user" on user_trades/orders)
        sub_err: str | None = None
        if msg_type == "subscriptions":
            channels = data.get("channels") or (payload.get("channels") if isinstance(payload, dict) else None) or []
            if isinstance(channels, list):
                for ch in channels:
                    if isinstance(ch, dict) and ch.get("error"):
                        sub_err = f"{ch.get('name', 'channel')}: {ch.get('error')}"
                        break

        is_auth_fail = (
            msg_type == "error"
            or data.get("success") is False
            or bool(sub_err)
            or (
                msg_type == "key-auth"
                and (
                    bool(data.get("error"))
                    or payload_status in {"failed", "error", "unauthorized", "rejected"}
                    or top_status in {"failed", "error", "unauthorized", "rejected", "invalid_signature", "request_expired", "ip_not_whitelisted"}
                )
            )
        )
        if is_auth_fail:
            err_msg = str(
                sub_err
                or data.get("message")
                or data.get("error")
                or (payload.get("status") if isinstance(payload, dict) else None)
                or top_status
                or data
            )
            self.private_connected = False
            self._private_subscribed = False
            self.last_error = f"Private WS: {err_msg}"
            self.audit_buffer.append({"kind": "WS_PRIVATE_ERROR", "payload": data})
            logger.warning("Delta private WS error payload: %s", data)
            err_low = err_msg.lower()
            if (
                msg_type == "key-auth"
                or bool(sub_err)
                or "auth" in err_low
                or "signature" in err_low
                or "key" in err_low
                or "ip" in err_low
                or "forbidden" in err_low
            ):
                return True
            return False

        if msg_type == "key-auth" and self._private_ws is not None and not self._private_subscribed:
            await self._send_private_subscribe(self._private_ws)

        if msg_type in {"key-auth", "subscriptions", "orders", "user_trades", "positions"}:
            if not self.private_connected:
                self.private_connected = True
                self.last_error = None
                if not self._private_first_connect and self.on_reconnect is not None:
                    try:
                        await self.on_reconnect()
                    except Exception as exc:
                        logger.warning("Private WS reconnect hook failed: %s", exc)
                self._private_first_connect = False

        if msg_type in {"orders", "user_trades", "positions"}:
            self.audit_buffer.append({"kind": "WS_PRIVATE", "channel": msg_type, "payload": data})
            if self.on_private_event is not None:
                await self.on_private_event(msg_type, data)
        return False

    def health_snapshot(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        pub_age_ms = (
            int((now - self.last_public_msg_at).total_seconds() * 1000)
            if self.last_public_msg_at
            else None
        )
        priv_age_ms = (
            int((now - self.last_private_msg_at).total_seconds() * 1000)
            if self.last_private_msg_at
            else None
        )
        return {
            "public_connected": self.public_connected,
            "private_connected": self.private_connected,
            "public_last_msg_age_ms": pub_age_ms,
            "private_last_msg_age_ms": priv_age_ms,
            "subscribed_symbols": sorted(self.subscribed_symbols),
            "last_error": self.last_error,
        }
