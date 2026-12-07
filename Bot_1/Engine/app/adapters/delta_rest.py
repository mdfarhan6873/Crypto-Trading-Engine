"""Delta Exchange India Live REST API v2 client with HMAC-SHA256, clock sync & rate tracking."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import hmac
import json
import time
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import settings
from app.models.domain import L2OrderBook, MarketQuote, OrderBookLevel, ProductSpec
from app.utils.decimal_math import (
    DEFAULT_INR_RATE,
    HUNDRED,
    ZERO,
    decimal_str,
    extract_delta_book_levels,
    parse_delta_quote,
    to_decimal,
)
from app.utils.logging import AuditRingBuffer


class DeltaApiError(RuntimeError):
    """Structured error carrying Delta HTTP status and JSON body."""

    def __init__(self, status_code: int, message: str, error_code: str | None = None, payload: Any = None) -> None:
        super().__init__(f"Delta API {status_code} ({error_code or 'error'}): {message}")
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload


class DeltaRestAdapter:
    """Async Live REST client for Delta Exchange India Production Mainnet."""

    def __init__(
        self,
        rest_url: str,
        cdn_url: str = "",
        api_key: str = "",
        api_secret: str = "",
        user_agent: str | None = None,
        timeout: float | None = None,
        audit_buffer: AuditRingBuffer | None = None,
        inr_rate: Decimal = DEFAULT_INR_RATE,
    ) -> None:
        self.rest_url = rest_url.rstrip("/")
        self.cdn_url = (cdn_url or rest_url).rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.user_agent = user_agent or settings.delta_user_agent
        self.timeout = timeout or settings.request_timeout_seconds
        self.audit_buffer = audit_buffer or AuditRingBuffer(maxlen=50)
        self.inr_rate = inr_rate

        self.rate_limit_remaining: int | None = None
        self.rate_limit_reset: int | None = None
        self.server_time_offset_sec: int = 0
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            limits=httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=30.0,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _update_clock_offset(self, date_header: str | None) -> None:
        if not date_header:
            return
        try:
            server_dt = email.utils.parsedate_to_datetime(date_header)
            if server_dt is not None:
                self.server_time_offset_sec = round(server_dt.timestamp() - time.time())
        except Exception:
            pass

    def _sign_headers(self, method: str, path: str, query_string: str = "", body_str: str = "") -> dict[str, str]:
        timestamp = str(int(time.time() + self.server_time_offset_sec))
        prehash = f"{method.upper()}{timestamp}{path}{query_string}{body_str}"
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "api-key": self.api_key,
            "timestamp": timestamp,
            "signature": signature,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        private: bool = False,
        use_cdn: bool = False,
        return_envelope: bool = False,
    ) -> Any:
        base = self.cdn_url if (use_cdn and not private) else self.rest_url
        query_string = f"?{urlencode(params)}" if params else ""
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        url = f"{base}{path}{query_string}"
        method_up = method.upper()

        if private:
            if not self.api_key or not self.api_secret:
                raise DeltaApiError(401, "Missing Delta API key or secret.", "missing_credentials")
            headers = self._sign_headers(method_up, path, query_string, body_str)
        else:
            headers = {"Accept": "application/json", "User-Agent": self.user_agent}

        backoff = 0.4
        clock_retried = False
        for attempt in range(3):
            try:
                resp = await self._client.request(
                    method=method_up,
                    url=url,
                    headers=headers,
                    content=body_str if body is not None else None,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # Safely retry idempotent reads/cancels/edits; avoid blind duplicate POST unless 429
                if attempt < 2 and method_up in {"GET", "PUT", "DELETE"}:
                    await asyncio.sleep(backoff)
                    backoff *= 2
                    if private:
                        headers = self._sign_headers(method_up, path, query_string, body_str)
                    continue
                raise DeltaApiError(504, f"Network/timeout error on {method_up} {path}: {exc}", "network_timeout") from exc

            self._update_clock_offset(resp.headers.get("Date"))
            rem = resp.headers.get("X-Rate-Limit-Remaining")
            rst = resp.headers.get("X-RATE-LIMIT-RESET")
            if rem and rem.isdigit():
                self.rate_limit_remaining = int(rem)
            if rst and rst.isdigit():
                self.rate_limit_reset = int(rst)

            try:
                data = resp.json()
            except Exception:
                data = {"raw_text": resp.text[:500]}

            self.audit_buffer.append(
                {
                    "kind": "REST",
                    "method": method_up,
                    "path": path,
                    "status": resp.status_code,
                    "rate_limit_remaining": self.rate_limit_remaining,
                    "headers": headers,
                    "request_body": body,
                    "response": data if resp.status_code >= 400 or path != "/v2/products" else {"count": len(data.get("result", []))},
                }
            )

            if resp.status_code == 429 or resp.status_code in {502, 503, 504}:
                if attempt < 2:
                    wait_sec = backoff
                    if resp.status_code == 429 and self.rate_limit_reset is not None:
                        # Handle relative ms or seconds reset headers cleanly
                        rst_val = float(self.rate_limit_reset)
                        if rst_val <= 10_000:
                            wait_sec = max(backoff, min(5.0, rst_val / 1000.0 if rst_val > 50 else rst_val))
                    await asyncio.sleep(wait_sec)
                    backoff *= 2
                    if private:
                        headers = self._sign_headers(method_up, path, query_string, body_str)
                    continue

            if resp.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
                err_obj = data.get("error", {}) if isinstance(data, dict) else {}
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                err_msg = (
                    err_obj.get("message") if isinstance(err_obj, dict) and err_obj.get("message") else str(data)
                )
                # Auto-recover once if local PC clock drifted from Delta server UTC
                err_low = f"{err_code or ''} {err_msg}".lower()
                if private and not clock_retried and resp.status_code == 401 and (
                    "expired" in err_low or "timestamp" in err_low or "signature" in err_low
                ):
                    clock_retried = True
                    headers = self._sign_headers(method_up, path, query_string, body_str)
                    continue
                raise DeltaApiError(resp.status_code, err_msg, err_code, data)

            if return_envelope:
                return data
            return data.get("result", data) if isinstance(data, dict) else data

        raise DeltaApiError(500, "Exceeded retry attempts.")

    async def get_products(self, use_cdn: bool = True) -> list[ProductSpec]:
        raw = await self._request(
            "GET",
            "/v2/products",
            params={"contract_types": "perpetual_futures", "states": "live"},
            private=False,
            use_cdn=use_cdn,
        )
        specs: list[ProductSpec] = []
        for item in raw or []:
            raw_im = item.get("initial_margin")
            raw_mm = item.get("maintenance_margin")
            im_ratio = (to_decimal(raw_im) / HUNDRED) if raw_im is not None else Decimal("0.01")
            mm_ratio = (to_decimal(raw_mm) / HUNDRED) if raw_mm is not None else Decimal("0.0025")
            specs.append(
                ProductSpec(
                    product_id=int(item["id"]),
                    symbol=item["symbol"],
                    contract_type=item.get("contract_type", "perpetual_futures"),
                    tick_size=to_decimal(item.get("tick_size"), Decimal("0.5")),
                    contract_value=to_decimal(item.get("contract_value"), Decimal("0.001")),
                    maker_commission_rate=to_decimal(item.get("maker_commission_rate"), Decimal("0.0002")),
                    taker_commission_rate=to_decimal(item.get("taker_commission_rate"), Decimal("0.0005")),
                    initial_margin=im_ratio,
                    maintenance_margin=mm_ratio,
                    settling_asset=str((item.get("settling_asset") or {}).get("symbol", "INR")),
                    quoting_asset=str((item.get("quoting_asset") or {}).get("symbol", "USD")),
                    trading_status=item.get("trading_status", "operational"),
                )
            )
        return specs

    async def get_ticker(self, symbol: str, use_cdn: bool = True) -> MarketQuote:
        res = await self._request("GET", f"/v2/tickers/{symbol}", private=False, use_cdn=use_cdn)
        return MarketQuote(**parse_delta_quote(res or {}, fallback_symbol=symbol))

    async def get_l2_orderbook(self, symbol: str) -> L2OrderBook:
        res = await self._request("GET", f"/v2/l2orderbook/{symbol}", private=False, use_cdn=False)
        bid_pairs = extract_delta_book_levels(res.get("buy") or res.get("bids"))
        ask_pairs = extract_delta_book_levels(res.get("sell") or res.get("asks"))
        bids = [OrderBookLevel(price=px, size=sz) for px, sz in bid_pairs]
        asks = [OrderBookLevel(price=px, size=sz) for px, sz in ask_pairs]
        return L2OrderBook(symbol=symbol, bids=bids, asks=asks)

    async def get_candles(self, symbol: str, resolution: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        """Fetch historical OHLCV candles from Delta /v2/history/candles (automatically chunked >1500 bars)."""
        res_secs = {
            "1m": 60,
            "3m": 180,
            "5m": 300,
            "15m": 900,
            "30m": 1800,
            "1h": 3600,
            "2h": 7200,
            "4h": 14400,
            "6h": 21600,
            "1d": 86400,
            "1w": 604800,
        }.get(resolution, 900)
        max_span = res_secs * 1500
        merged: dict[int, dict[str, Any]] = {}

        if (end_ts - start_ts) <= max_span:
            res = await self._request(
                "GET",
                "/v2/history/candles",
                params={"symbol": symbol, "resolution": resolution, "start": start_ts, "end": end_ts},
                private=False,
            )
            for c in res or []:
                t = int(c.get("time", 0) or 0)
                if t > 0:
                    merged[t] = c
        else:
            cur_end = end_ts
            chunks = 0
            while cur_end > start_ts and chunks < 10:
                cur_start = max(start_ts, cur_end - max_span)
                try:
                    res = await self._request(
                        "GET",
                        "/v2/history/candles",
                        params={"symbol": symbol, "resolution": resolution, "start": cur_start, "end": cur_end},
                        private=False,
                    )
                    for c in res or []:
                        t = int(c.get("time", 0) or 0)
                        if t > 0:
                            merged[t] = c
                except Exception:
                    if not merged:
                        raise
                    break
                cur_end = cur_start - res_secs
                chunks += 1

        return [merged[k] for k in sorted(merged.keys())]

    async def get_profile(self) -> dict[str, Any]:
        return await self._request("GET", "/v2/profile", private=True)

    async def get_wallet_balance_inr(self) -> tuple[Decimal, Decimal]:
        balances = await self._request("GET", "/v2/wallet/balances", private=True)
        # Check direct INR balance first ONLY if it holds actual non-zero funds
        for item in balances or []:
            asset = str(item.get("asset_symbol") or (item.get("asset") or {}).get("symbol") or "").upper()
            if asset == "INR":
                avail = to_decimal(item.get("available_balance"))
                bal = to_decimal(item.get("balance"))
                if avail > ZERO or bal > ZERO:
                    return avail, bal

        # Delta Exchange India wallets commonly settle/store margin in USD while displaying INR
        for preferred_asset in ("USD", "USDT", "USDC"):
            for item in balances or []:
                asset = str(item.get("asset_symbol") or (item.get("asset") or {}).get("symbol") or "").upper()
                if asset == preferred_asset:
                    avail = to_decimal(item.get("available_balance"))
                    bal = to_decimal(item.get("balance"))
                    if avail > ZERO or bal > ZERO:
                        return avail * self.inr_rate, bal * self.inr_rate

        if balances:
            first = balances[0]
            avail = to_decimal(first.get("available_balance"))
            bal = to_decimal(first.get("balance"))
            asset = str(first.get("asset_symbol") or (first.get("asset") or {}).get("symbol") or "").upper()
            mult = self.inr_rate if asset in {"USD", "USDT", "USDC"} else Decimal("1")
            return avail * mult, bal * mult
        return ZERO, ZERO

    async def get_positions(self, product_id: int | None = None) -> list[dict[str, Any]]:
        params = {"product_ids": str(product_id)} if product_id is not None else None
        return await self._request("GET", "/v2/positions/margined", params=params, private=True) or []

    async def get_position(self, product_id: int) -> dict[str, Any] | None:
        """Fetch real-time position via /v2/positions (zero lag) with /v2/positions/margined fallback."""
        try:
            rt = await self._request(
                "GET",
                "/v2/positions",
                params={"product_id": product_id},
                private=True,
            )
            if isinstance(rt, dict) and "size" in rt:
                return {
                    "product_id": product_id,
                    "size": rt.get("size", 0),
                    "entry_price": rt.get("entry_price") or "0",
                }
        except Exception:
            pass

        rows = await self.get_positions(product_id=product_id)
        for row in rows:
            if int(row.get("product_id", -1)) == product_id:
                return row
        return None

    async def get_open_orders(self, product_id: int | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"states": "open,pending", "page_size": 100}
        if product_id is not None:
            params["product_ids"] = str(product_id)
        rows = await self._request(
            "GET",
            "/v2/orders",
            params=params,
            private=True,
        ) or []
        if product_id is not None:
            rows = [r for r in rows if int(r.get("product_id") or -1) == product_id]
        return rows

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        try:
            return await self._request("GET", f"/v2/orders/client_order_id/{client_order_id}", private=True)
        except DeltaApiError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def _paginated_history(
        self,
        path: str,
        product_id: int | None = None,
        page_size: int = 100,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
        max_pages: int = 3,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        after: str | None = None
        target = max(1, page_size)
        per_page = min(target, 100)

        for _ in range(max_pages):
            params: dict[str, Any] = {"page_size": per_page}
            if product_id is not None:
                params["product_ids"] = str(product_id)
            if start_time_us is not None:
                params["start_time"] = int(start_time_us)
            if end_time_us is not None:
                params["end_time"] = int(end_time_us)
            if after:
                params["after"] = after

            envelope = await self._request("GET", path, params=params, private=True, return_envelope=True)
            rows = envelope.get("result", envelope) if isinstance(envelope, dict) else (envelope or [])
            if isinstance(rows, list):
                for r in rows:
                    if product_id is not None and r.get("product_id") is not None and int(r.get("product_id")) != product_id:
                        continue
                    collected.append(r)
            meta = envelope.get("meta") if isinstance(envelope, dict) else None
            after = str(meta.get("after")) if isinstance(meta, dict) and meta.get("after") else None
            if not after or len(collected) >= target or not rows:
                break

        return collected[:target]

    async def get_fills(
        self,
        product_id: int | None = None,
        page_size: int = 50,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginated_history(
            "/v2/fills",
            product_id=product_id,
            page_size=page_size,
            start_time_us=start_time_us,
            end_time_us=end_time_us,
        )

    async def get_orders_history(
        self,
        product_id: int | None = None,
        page_size: int = 100,
        start_time_us: int | None = None,
        end_time_us: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._paginated_history(
            "/v2/orders/history",
            product_id=product_id,
            page_size=page_size,
            start_time_us=start_time_us,
            end_time_us=end_time_us,
        )

    async def set_leverage(self, product_id: int, leverage: int) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v2/orders/leverage",
            body={"product_id": product_id, "leverage": str(leverage)},
            private=True,
        )

    async def change_margin(self, product_id: int, delta_inr: Decimal) -> dict[str, Any]:
        # Delta India futures settle in USD; convert user INR delta -> USD before submitting
        delta_usd = (delta_inr / self.inr_rate).quantize(Decimal("0.01"))
        return await self._request(
            "POST",
            "/v2/positions/change_margin",
            body={"product_id": product_id, "delta_margin": decimal_str(delta_usd)},
            private=True,
        )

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
        payload: dict[str, Any] = {
            "product_id": product_id,
            "size": int(size),
            "side": side,
            "order_type": order_type,
            "client_order_id": client_order_id,
        }
        if order_type == "limit_order":
            payload["limit_price"] = decimal_str(limit_price)
            payload["time_in_force"] = "gtc"
            if post_only:
                payload["post_only"] = "true"
        if reduce_only:
            payload["reduce_only"] = "true"
        return await self._request("POST", "/v2/orders", body=payload, private=True)

    async def edit_order(self, order_id: str, product_id: int, limit_price: Decimal, size: int) -> dict[str, Any]:
        return await self._request(
            "PUT",
            "/v2/orders",
            body={
                "id": int(order_id) if str(order_id).isdigit() else order_id,
                "product_id": product_id,
                "limit_price": decimal_str(limit_price),
                "size": int(size),
            },
            private=True,
        )

    async def cancel_order(self, order_id: str, product_id: int) -> dict[str, Any]:
        return await self._request(
            "DELETE",
            "/v2/orders",
            body={"id": int(order_id) if str(order_id).isdigit() else order_id, "product_id": product_id},
            private=True,
        )

    async def cancel_all_orders(self, product_id: int) -> dict[str, Any]:
        return await self._request(
            "DELETE",
            "/v2/orders/all",
            body={"product_id": product_id},
            private=True,
        )
