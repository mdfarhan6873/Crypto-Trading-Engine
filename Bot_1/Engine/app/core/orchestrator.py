"""Ultra-light Live Bot Orchestrator, Non-Blocking Quote Coalescer, Watchdogs & WS Broadcaster."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx

from app.adapters.base import ExchangeAdapter
from app.adapters.delta_rest import DeltaRestAdapter
from app.adapters.delta_ws import DeltaWebSocketManager
from app.config import settings
from app.core.center_engine import (
    apply_buy_fill,
    apply_recorded_grid_sell_fill,
    compute_next_buy_price,
    compute_next_sell_price,
    compute_usable_inr_budget,
    evaluate_tick_actions,
    shift_window_on_flat_rally_step,
)
from app.core.grid_sync import (
    bot_order_prefix,
    is_within_delta_price_band,
    sync_sliding_grid_with_exchange,
)
from app.core.reconciler import (
    ensure_bot_contract_size_safe,
    fetch_live_products,
    fetch_live_ticker,
    reconcile_bot_with_exchange,
)
from app.db.client import RedisManager
from app.db.repositories import TradingRepository
from app.models.domain import (
    DEFAULT_ADMIN_USER_ID,
    BotDocument,
    BotStatus,
    EnvironmentProfile,
    ExecutionPoint,
    L2OrderBook,
    MarketQuote,
    OrderRecord,
    OrderSide,
    PositionLot,
    ProductSpec,
    SystemEvent,
    TradeFill,
    UserAccount,
)
from app.utils.crypto import SecretVault, hash_password
from app.utils.decimal_math import ZERO, decimal_str, extract_fill_fee_gst_inr, to_decimal
from app.utils.logging import AuditRingBuffer

logger = logging.getLogger(__name__)


def _default_products() -> dict[str, ProductSpec]:
    """Minimal fallback specs for core Delta India futures until /v2/products refreshes."""
    return {
        "BTCUSD": ProductSpec(
            product_id=27,
            symbol="BTCUSD",
            tick_size=Decimal("0.5"),
            contract_value=Decimal("0.001"),
        ),
        "ETHUSD": ProductSpec(
            product_id=3136,
            symbol="ETHUSD",
            tick_size=Decimal("0.05"),
            contract_value=Decimal("0.01"),
        ),
        "SOLUSD": ProductSpec(
            product_id=19553,
            symbol="SOLUSD",
            tick_size=Decimal("0.01"),
            contract_value=Decimal("0.1"),
        ),
    }


class BotOrchestrator:
    """
    Single-environment Live Delta Exchange India Orchestrator:
    - Fixed Dip/Jump SxS Sliding Grid (`RECORDED_POINT_GRID` + `FIXED_LIMIT_BOOK`)
    - Non-blocking per-bot latest-quote coalescing (zero WS stall under REST latency)
    - Concurrent multi-coin startup & 15s periodic reconciliation
    - Persistent Docker Redis state + atomic fill deduplication
    """

    def __init__(self, redis: RedisManager, repo: TradingRepository) -> None:
        self.redis = redis
        self.repo = repo
        self.vault = SecretVault(settings.app_encryption_key)
        self.audit_buffer = AuditRingBuffer(maxlen=50)

        self.active_env: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET
        self.rest_adapters: dict[EnvironmentProfile, Any] = {}
        self.user_rest_adapters: dict[str, Any] = {}
        self.ws_managers: dict[EnvironmentProfile, DeltaWebSocketManager] = {}
        self.user_ws_managers: dict[str, DeltaWebSocketManager] = {}

        self.bot_locks: dict[str, asyncio.Lock] = {}
        self.wallet_margin_lock = asyncio.Lock()
        self._wallet_cache: dict[EnvironmentProfile, tuple[Decimal, Decimal, datetime]] = {}
        self._user_wallet_cache: dict[str, tuple[Decimal, Decimal, datetime]] = {}
        self._account_cache: dict[EnvironmentProfile, tuple[dict[str, Any], datetime]] = {}
        self._user_account_cache: dict[str, tuple[dict[str, Any], datetime]] = {}
        self._live_exch_size: dict[tuple[EnvironmentProfile, int], tuple[int, datetime]] = {}
        self._user_live_exch_size: dict[tuple[str, int], tuple[int, datetime]] = {}
        self._ro_lock_retry_ts: dict[str, datetime] = {}
        self._reconcile_debounce_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_quotes: dict[str, MarketQuote] = {}
        self._quote_workers: dict[str, asyncio.Task[None]] = {}

        self.quotes: dict[str, MarketQuote] = {}
        self.quotes_by_env: dict[tuple[EnvironmentProfile, str], MarketQuote] = {}
        self.orderbooks: dict[str, L2OrderBook] = {}
        self.products: dict[str, ProductSpec] = _default_products()

        self.ui_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.ui_subscriber_users: dict[asyncio.Queue[dict[str, Any]], str] = {}
        self.has_leader_lock: bool = False
        self.started_at: datetime = datetime.now(timezone.utc)
        self._last_product_sync_ts: float = 0.0
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._running = False

    def _get_bot_lock(self, bot_id: str) -> asyncio.Lock:
        lock = self.bot_locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self.bot_locks[bot_id] = lock
        return lock

    def invalidate_wallet_cache(
        self, env: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET, user_id: str | None = None
    ) -> None:
        if user_id:
            self._user_wallet_cache.pop(user_id, None)
            self._user_account_cache.pop(user_id, None)
            if user_id == DEFAULT_ADMIN_USER_ID:
                self._wallet_cache.pop(env, None)
                self._account_cache.pop(env, None)
        else:
            self._wallet_cache.pop(env, None)
            self._account_cache.pop(env, None)
            self._user_wallet_cache.clear()
            self._user_account_cache.clear()

    async def get_cached_wallet_balance_inr(
        self,
        env: EnvironmentProfile,
        adapter: ExchangeAdapter,
        force: bool = False,
        ttl_seconds: float = 3.0,
        user_id: str | None = None,
    ) -> tuple[Decimal, Decimal]:
        uid = user_id or DEFAULT_ADMIN_USER_ID
        now = datetime.now(timezone.utc)
        if not force and uid in self._user_wallet_cache:
            avail, total, cached_at = self._user_wallet_cache[uid]
            if (now - cached_at).total_seconds() <= ttl_seconds:
                return avail, total
        avail, total = await adapter.get_wallet_balance_inr()
        self._user_wallet_cache[uid] = (avail, total, now)
        if uid == DEFAULT_ADMIN_USER_ID:
            self._wallet_cache[env] = (avail, total, now)
        return avail, total

    async def _resolve_live_credentials(self, user_id: str | None = None) -> tuple[str, str, dict[str, str]]:
        """Resolve per-user encrypted Delta API credentials cleanly without cross-user .env leakage."""
        uid = user_id or DEFAULT_ADMIN_USER_ID
        ep = settings.endpoints_for("INDIA_MAINNET")
        if uid != DEFAULT_ADMIN_USER_ID:
            api_key = ""
            api_secret = ""
            stored = await self.repo.get_credentials(EnvironmentProfile.INDIA_MAINNET, user_id=uid)
            if stored:
                try:
                    api_key = self.vault.decrypt(stored.get("api_key_encrypted", ""))
                    api_secret = self.vault.decrypt(stored.get("api_secret_encrypted", ""))
                except ValueError as exc:
                    logger.warning("Failed to decrypt API credentials for %s: %s", uid, exc)
            return api_key, api_secret, ep

        api_key = ep["api_key"]
        api_secret = ep["api_secret"]
        if not (api_key and api_secret):
            stored = await self.repo.get_credentials(EnvironmentProfile.INDIA_MAINNET, user_id=DEFAULT_ADMIN_USER_ID)
            if stored:
                try:
                    api_key = api_key or self.vault.decrypt(stored.get("api_key_encrypted", ""))
                    api_secret = api_secret or self.vault.decrypt(stored.get("api_secret_encrypted", ""))
                except ValueError as exc:
                    logger.warning("Failed to decrypt stored Admin API credentials: %s", exc)
        return api_key, api_secret, ep

    async def get_adapter(
        self, env: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET, user_id: str | None = None
    ) -> ExchangeAdapter:
        uid = user_id or DEFAULT_ADMIN_USER_ID
        target = EnvironmentProfile.INDIA_MAINNET

        # Preserve single-user test mocks assigned directly to `orch.rest_adapters[INDIA_MAINNET]` for Admin
        if uid == DEFAULT_ADMIN_USER_ID and target in self.rest_adapters:
            test_or_env_adapter = self.rest_adapters[target]
            if isinstance(test_or_env_adapter, DeltaRestAdapter):
                api_key, api_secret, _ = await self._resolve_live_credentials(uid)
                if api_key != test_or_env_adapter.api_key or api_secret != test_or_env_adapter.api_secret:
                    await test_or_env_adapter.close()
                    del self.rest_adapters[target]
                    self.user_rest_adapters.pop(uid, None)
                else:
                    self.user_rest_adapters[uid] = test_or_env_adapter
                    return test_or_env_adapter
            else:
                self.user_rest_adapters[uid] = test_or_env_adapter
                return test_or_env_adapter

        if uid in self.user_rest_adapters:
            existing = self.user_rest_adapters[uid]
            if isinstance(existing, DeltaRestAdapter):
                api_key, api_secret, _ = await self._resolve_live_credentials(uid)
                if api_key != existing.api_key or api_secret != existing.api_secret:
                    await existing.close()
                    del self.user_rest_adapters[uid]
                else:
                    return existing
            else:
                return existing

        api_key, api_secret, ep = await self._resolve_live_credentials(uid)
        adapter = DeltaRestAdapter(
            rest_url=ep["rest_url"],
            cdn_url=ep["cdn_url"],
            api_key=api_key,
            api_secret=api_secret,
            audit_buffer=self.audit_buffer,
        )
        self.user_rest_adapters[uid] = adapter
        if uid == DEFAULT_ADMIN_USER_ID:
            self.rest_adapters[target] = adapter
        return adapter

    async def get_account_overview(
        self,
        env: EnvironmentProfile | None = None,
        force: bool = False,
        ttl_seconds: float = 5.0,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch live Delta Exchange wallet balance & open positions for a specific user account."""
        target_env = env or self.active_env
        uid = user_id or DEFAULT_ADMIN_USER_ID
        now = datetime.now(timezone.utc)
        if not force and uid in self._user_account_cache:
            cached_payload, cached_at = self._user_account_cache[uid]
            if (now - cached_at).total_seconds() <= ttl_seconds:
                return cached_payload

        adapter = await self.get_adapter(target_env, user_id=uid)
        api_key, api_secret, _ = await self._resolve_live_credentials(uid)
        has_creds = bool(api_key and api_secret) or not isinstance(adapter, DeltaRestAdapter)

        inr_rate = Decimal("85")
        avail_inr = ZERO
        total_inr = ZERO
        wallet_connected = False
        error_msg: str | None = None if has_creds else "Connect your Delta Exchange API key to sync live balance"
        raw_positions: list[dict[str, Any]] = []
        raw_orders: list[dict[str, Any]] = []

        if has_creds:
            async def _safe_wallet():
                return await self.get_cached_wallet_balance_inr(target_env, adapter, force=force, user_id=uid)

            async def _safe_positions():
                return await adapter.get_positions(product_id=None)

            async def _safe_orders():
                return await adapter.get_open_orders(product_id=None)

            w_res, p_res, o_res = await asyncio.gather(
                _safe_wallet(), _safe_positions(), _safe_orders(), return_exceptions=True
            )
            if isinstance(w_res, tuple):
                avail_inr, total_inr = w_res
                wallet_connected = True
            elif isinstance(w_res, Exception):
                error_msg = str(w_res)

            if isinstance(p_res, list):
                raw_positions = p_res
            elif isinstance(p_res, Exception):
                error_msg = error_msg or str(p_res)

            if isinstance(o_res, list):
                raw_orders = o_res

        bots = await self.repo.list_bots(environment=target_env.value, user_id=uid)
        bot_by_symbol = {b.symbol: b for b in bots if b.status != BotStatus.STOPPED}

        orders_by_pid: dict[int, list[dict[str, Any]]] = {}
        for o in raw_orders:
            pid = int(o.get("product_id", -1))
            orders_by_pid.setdefault(pid, []).append(o)

        holdings: list[dict[str, Any]] = []
        total_upnl_inr = ZERO
        total_pos_margin_inr = ZERO

        for pos in raw_positions:
            pid = int(pos.get("product_id", -1))
            prod_obj = pos.get("product") or {}
            sym = str(pos.get("product_symbol") or prod_obj.get("symbol") or "")
            if not sym:
                matched_prod = next((p for p in self.products.values() if p.product_id == pid), None)
                sym = matched_prod.symbol if matched_prod else f"PID_{pid}"

            size = int(Decimal(str(pos.get("size", 0))))
            if size == 0:
                continue

            entry_px = to_decimal(pos.get("entry_price"), ZERO)
            quote = self.quotes.get(sym)
            mark_px = to_decimal(pos.get("mark_price"), quote.mark_price if quote else entry_px)
            settling = str((prod_obj.get("settling_asset") or {}).get("symbol", "USD")).upper()
            mult = Decimal("1") if settling == "INR" else inr_rate

            margin_inr = (to_decimal(pos.get("margin"), ZERO) * mult).quantize(Decimal("0.01"))
            upnl_inr = (to_decimal(pos.get("unrealized_pnl"), ZERO) * mult).quantize(Decimal("0.01"))
            total_upnl_inr += upnl_inr
            total_pos_margin_inr += margin_inr

            bot = bot_by_symbol.get(sym)
            bot_prefix = bot_order_prefix(bot.bot_id) if bot else ""
            pid_orders = orders_by_pid.get(pid, [])
            ext_ro_qty = sum(
                int(Decimal(str(o.get("unfilled_size") or o.get("size") or 0)))
                for o in pid_orders
                if str(o.get("side", "")).lower() == "sell"
                and o.get("reduce_only")
                and (not bot_prefix or not str(o.get("client_order_id") or "").startswith(bot_prefix))
            )

            holdings.append(
                {
                    "symbol": sym,
                    "product_id": pid,
                    "size": size,
                    "side": "long" if size > 0 else "short",
                    "entry_price_usd": entry_px,
                    "mark_price_usd": mark_px,
                    "ltp_usd": quote.ltp if quote else mark_px,
                    "liquidation_price_usd": to_decimal(pos.get("liquidation_price"), ZERO),
                    "margin_inr": margin_inr,
                    "unrealized_pnl_inr": upnl_inr,
                    "open_orders_count": len(pid_orders),
                    "external_ro_sell_qty": ext_ro_qty,
                    "managed_bot_id": bot.bot_id if bot else None,
                    "managed_bot_status": bot.status.value if bot else None,
                    "recorded_center_usd": bot.center_point_usd if bot else None,
                    "next_buy_price_usd": bot.next_buy_price_usd if bot else None,
                    "next_sell_price_usd": bot.next_sell_price_usd if bot else None,
                }
            )

        overall_realized_inr = sum((b.stats_inr.net_realized_pnl_inr for b in bots), ZERO).quantize(Decimal("0.01"))
        realized_24h_inr, realized_24h_trades = await self.repo.sum_24h_net_pnl_inr(
            environment=target_env.value,
            cutoff=now - timedelta(hours=24),
            user_id=uid,
        )
        payload = {
            "environment": target_env.value,
            "user_id": uid,
            "wallet_connected": wallet_connected,
            "error": error_msg,
            "captured_at": now.isoformat(),
            "realized_24h_pnl_inr": realized_24h_inr,
            "realized_24h_trades_count": realized_24h_trades,
            "overall_realized_pnl_inr": overall_realized_inr,
            "wallet": {
                "available_inr": avail_inr.quantize(Decimal("0.01")),
                "total_inr": total_inr.quantize(Decimal("0.01")),
                "used_margin_inr": max(ZERO, total_inr - avail_inr).quantize(Decimal("0.01")),
                "position_margin_inr": total_pos_margin_inr.quantize(Decimal("0.01")),
                "unrealized_pnl_inr": total_upnl_inr.quantize(Decimal("0.01")),
                "available_usd": (avail_inr / inr_rate).quantize(Decimal("0.01")),
                "total_usd": (total_inr / inr_rate).quantize(Decimal("0.01")),
            },
            "holdings": holdings,
            "holdings_count": len(holdings),
        }
        self._user_account_cache[uid] = (payload, now)
        if uid == DEFAULT_ADMIN_USER_ID:
            self._account_cache[target_env] = (payload, now)
        return payload

    async def _refresh_live_products(self, adapter: ExchangeAdapter) -> None:
        """Pull live product specs (including contract_value changes) into memory and Redis."""
        products = await fetch_live_products(adapter)
        if products:
            for p in products:
                self.products[p.symbol] = p
            await self.repo.upsert_products(products)
        self._last_product_sync_ts = time.monotonic()

    async def _reconcile_one_bot(self, bot: BotDocument, run_startup_catchup: bool = False) -> None:
        if bot.status in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}:
            return
        product = self.products.get(bot.symbol)
        if product is None:
            return
        try:
            adapter = await self.get_adapter(bot.environment, user_id=bot.user_id)
            async with self._get_bot_lock(bot.bot_id):
                latest = await self.repo.get_bot(bot.bot_id, user_id=bot.user_id)
                if latest and latest.status not in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}:
                    prev_status = latest.status
                    res = await reconcile_bot_with_exchange(
                        latest, self.repo, adapter, product, run_startup_catchup=run_startup_catchup
                    )
                    if isinstance(res, dict) and res.get("contract_size_halted") and prev_status != BotStatus.CONTRACT_SIZE_HALTED:
                        await self.broadcast(
                            {
                                "event": "bot_status_changed",
                                "data": {
                                    "bot_id": latest.bot_id,
                                    "user_id": latest.user_id,
                                    "status": BotStatus.CONTRACT_SIZE_HALTED.value,
                                },
                            },
                            user_id=latest.user_id,
                        )
        except Exception as exc:
            logger.warning("Reconcile failed for %s: %s", bot.bot_id, exc)

    async def _bootstrap_admin_and_migrate(self) -> None:
        """Idempotently migrate existing single-tenant live data under Admin and sync Admin credentials from .env."""
        migrated = await self.repo.migrate_legacy_to_admin(DEFAULT_ADMIN_USER_ID)
        admin_email, admin_pw, admin_name = settings.get_initial_admin_config()
        dash_tok = settings.get_dashboard_auth_token()
        effective_pw = admin_pw or dash_tok
        existing_admin = await self.repo.get_user(DEFAULT_ADMIN_USER_ID)
        has_legacy_env_keys = bool(settings.endpoints_for("INDIA_MAINNET").get("api_key"))

        if existing_admin is None:
            if migrated or effective_pw or settings.is_multi_user_configured() or has_legacy_env_keys:
                if effective_pw:
                    admin_user = UserAccount(
                        user_id=DEFAULT_ADMIN_USER_ID,
                        email=admin_email,
                        display_name=admin_name,
                        password_hash=hash_password(effective_pw),
                        role="admin",
                    )
                    await self.repo.save_user(admin_user)
        elif effective_pw and admin_pw:
            updated_admin = existing_admin.model_copy(
                update={
                    "email": admin_email,
                    "display_name": admin_name,
                    "password_hash": hash_password(admin_pw),
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            await self.repo.save_user(updated_admin)

    async def start(self) -> None:
        """Start Live engine, migrate legacy data cleanly, acquire Redis leader lock, and launch WS/watchdogs."""
        self._running = True
        if self.redis.connected:
            try:
                self.has_leader_lock = await self.redis.acquire_leader_lock(ttl_seconds=15)
            except Exception as exc:
                logger.warning("Initial leader lock failed: %s", exc)
                self.has_leader_lock = False
        else:
            self.has_leader_lock = True

        await self._bootstrap_admin_and_migrate()

        try:
            public_adapter = await self.get_adapter(self.active_env, user_id=DEFAULT_ADMIN_USER_ID)
            await self._refresh_live_products(public_adapter)
        except Exception as exc:
            logger.warning("Startup product sync skipped/offline: %s", exc)

        bots = await self.repo.list_bots(environment=self.active_env.value)
        active_syms: set[str] = set()
        reconcile_coros = []
        for bot in bots:
            if bot.status != BotStatus.STOPPED:
                changed_legacy = False
                if (
                    bot.strategy_config.exit_mode != "FIXED_LIMIT_BOOK"
                    or bot.strategy_config.strategy_mode != "RECORDED_POINT_GRID"
                ):
                    bot.strategy_config.strategy_mode = "RECORDED_POINT_GRID"
                    bot.strategy_config.exit_mode = "FIXED_LIMIT_BOOK"
                    bot.strategy_config.trailing_tp_callback_pct = ZERO
                    changed_legacy = True
                if (
                    bot.status == BotStatus.FUNDING_FREEZE
                    or bot.last_safeguard_reason == "EXTREME_POSITIVE_FUNDING_FREEZE"
                ):
                    open_lots_for_bot = await self.repo.list_lots(bot.bot_id, only_open=True, user_id=bot.user_id)
                    bot.status = BotStatus.HOLDING_ACTIVE if open_lots_for_bot else BotStatus.ARMED_FLAT
                    if bot.last_safeguard_reason == "EXTREME_POSITIVE_FUNDING_FREEZE":
                        bot.last_safeguard_reason = None
                    changed_legacy = True
                if changed_legacy:
                    await self.repo.save_bot(bot)
                active_syms.add(bot.symbol)
                reconcile_coros.append(self._reconcile_one_bot(bot, run_startup_catchup=True))

        if reconcile_coros:
            await asyncio.gather(*reconcile_coros, return_exceptions=True)

        await self._ensure_ws_started(self.active_env, extra_symbols=active_syms, user_id=DEFAULT_ADMIN_USER_ID)
        for usr in await self.repo.list_users():
            if usr.user_id != DEFAULT_ADMIN_USER_ID and not usr.disabled:
                creds = await self.repo.get_credentials(self.active_env, user_id=usr.user_id)
                if creds and creds.get("api_key_encrypted"):
                    try:
                        await self._ensure_ws_started(self.active_env, user_id=usr.user_id)
                    except Exception:
                        pass

        self._bg_tasks.append(asyncio.create_task(self._leader_heartbeat_loop(), name="leader_heartbeat"))
        self._bg_tasks.append(asyncio.create_task(self._reconcile_loop(), name="reconciler_15s"))
        self._bg_tasks.append(asyncio.create_task(self._market_fallback_loop(), name="rest_fallback_8s"))

    async def shutdown(self) -> None:
        """Stop watchdogs, quote workers, WS/REST adapters, and release Redis leader lock."""
        self._running = False
        pending_tasks = (
            list(self._bg_tasks)
            + list(self._reconcile_debounce_tasks.values())
            + list(self._quote_workers.values())
        )
        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        self._reconcile_debounce_tasks.clear()
        self._quote_workers.clear()
        self._pending_quotes.clear()

        stopped_ws: set[int] = set()
        for ws in list(self.ws_managers.values()) + list(self.user_ws_managers.values()):
            if id(ws) not in stopped_ws:
                stopped_ws.add(id(ws))
                await ws.stop()
        self.ws_managers.clear()
        self.user_ws_managers.clear()

        closed_rest: set[int] = set()
        for rest in list(self.rest_adapters.values()) + list(self.user_rest_adapters.values()):
            if id(rest) not in closed_rest:
                closed_rest.add(id(rest))
                if hasattr(rest, "close"):
                    await rest.close()
        self.rest_adapters.clear()
        self.user_rest_adapters.clear()
        if self.redis.connected and self.has_leader_lock:
            try:
                await self.redis.release_leader_lock()
            except Exception:
                pass

    async def _ensure_ws_started(
        self,
        env: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET,
        extra_symbols: set[str] | None = None,
        user_id: str | None = None,
    ) -> DeltaWebSocketManager:
        target = EnvironmentProfile.INDIA_MAINNET
        uid = user_id or DEFAULT_ADMIN_USER_ID

        if uid == DEFAULT_ADMIN_USER_ID:
            if target in self.ws_managers:
                ws_mgr = self.ws_managers[target]
                for sym in extra_symbols or set():
                    await ws_mgr.ensure_symbol_subscribed(sym)
                return ws_mgr

            api_key, api_secret, ep = await self._resolve_live_credentials(uid)
            ws = DeltaWebSocketManager(
                ws_public_url=ep["ws_public_url"],
                ws_private_url=ep["ws_private_url"],
                api_key=api_key,
                api_secret=api_secret,
                on_quote=lambda q: self.enqueue_market_quote(q, source_env=target),
                on_orderbook=self.handle_orderbook,
                on_private_event=lambda ch, p, u=uid: self.handle_private_event(target, ch, p, user_id=u),
                on_reconnect=lambda: self._on_ws_reconnect(target, user_id=uid),
                time_offset_fn=lambda u=uid: (
                    self.user_rest_adapters[u].server_time_offset_sec
                    if u in self.user_rest_adapters and hasattr(self.user_rest_adapters[u], "server_time_offset_sec")
                    else 0
                ),
                audit_buffer=self.audit_buffer,
            )
            if extra_symbols:
                ws.subscribed_symbols.update(extra_symbols)
            self.ws_managers[target] = ws
            self.user_ws_managers[uid] = ws
            await ws.start()
            return ws

        if extra_symbols and target in self.ws_managers:
            pub_ws = self.ws_managers[target]
            for sym in extra_symbols:
                await pub_ws.ensure_symbol_subscribed(sym)

        if uid in self.user_ws_managers:
            return self.user_ws_managers[uid]

        api_key, api_secret, ep = await self._resolve_live_credentials(uid)
        priv_ws = DeltaWebSocketManager(
            ws_public_url="",
            ws_private_url=ep["ws_private_url"],
            api_key=api_key,
            api_secret=api_secret,
            on_private_event=lambda ch, p, u=uid: self.handle_private_event(target, ch, p, user_id=u),
            on_reconnect=lambda u=uid: self._on_ws_reconnect(target, user_id=u),
            time_offset_fn=lambda u=uid: (
                self.user_rest_adapters[u].server_time_offset_sec
                if u in self.user_rest_adapters and hasattr(self.user_rest_adapters[u], "server_time_offset_sec")
                else 0
            ),
            audit_buffer=self.audit_buffer,
        )
        self.user_ws_managers[uid] = priv_ws
        await priv_ws.start()
        return priv_ws

    async def restart_ws(
        self, env: EnvironmentProfile = EnvironmentProfile.INDIA_MAINNET, user_id: str | None = None
    ) -> None:
        target = EnvironmentProfile.INDIA_MAINNET
        uid = user_id or DEFAULT_ADMIN_USER_ID
        if uid == DEFAULT_ADMIN_USER_ID:
            old = self.ws_managers.pop(target, None)
            self.user_ws_managers.pop(uid, None)
        else:
            old = self.user_ws_managers.pop(uid, None)

        extra_syms: set[str] = set()
        if old is not None:
            extra_syms = set(old.subscribed_symbols)
            await old.stop()
        bots = await self.repo.list_bots(
            environment=target.value, user_id=uid if uid != DEFAULT_ADMIN_USER_ID else None
        )
        for b in bots:
            if b.status != BotStatus.STOPPED:
                extra_syms.add(b.symbol)
        await self._ensure_ws_started(target, extra_symbols=extra_syms, user_id=uid)

    async def _on_ws_reconnect(self, env: EnvironmentProfile, user_id: str | None = None) -> None:
        try:
            bots = await self.repo.list_bots(environment=env.value, user_id=user_id)
            coros = [self._reconcile_one_bot(bot, run_startup_catchup=True) for bot in bots if bot.status != BotStatus.STOPPED]
            if coros:
                await asyncio.gather(*coros, return_exceptions=True)
        except Exception as exc:
            logger.warning("WS reconnect reconciliation warning: %s", exc)
            logger.warning("WS reconnect reconcile warning: %s", exc)

    async def _leader_heartbeat_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(5)
                if not self.redis.url:
                    self.has_leader_lock = True
                    continue
                was_connected = self.redis.connected
                if not was_connected:
                    try:
                        await self.redis.connect()
                    except Exception as exc:
                        self.redis.last_error = str(exc)
                        self.has_leader_lock = True
                        continue
                if self.has_leader_lock:
                    self.has_leader_lock = await self.redis.renew_leader_lock(ttl_seconds=15)
                else:
                    self.has_leader_lock = await self.redis.acquire_leader_lock(ttl_seconds=15)
                if not was_connected and self.redis.connected:
                    # Hydrate persisted Live bots/lots from Redis upon late recovery
                    bots = await self.repo.list_bots(environment=self.active_env.value)
                    for b in bots:
                        await self.repo.list_lots(b.bot_id, only_open=True)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.redis.connected = False
                self.has_leader_lock = True
                logger.warning("Leader heartbeat transient error (will retry): %s", exc)

    async def _reconcile_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(settings.reconcile_interval_seconds)
                if not self.has_leader_lock:
                    continue
                if len(self.products) <= 3 or (time.monotonic() - self._last_product_sync_ts) >= 60.0:
                    try:
                        public_adapter = await self.get_adapter(self.active_env)
                        await self._refresh_live_products(public_adapter)
                    except Exception:
                        pass
                bots = await self.repo.list_bots(environment=self.active_env.value)
                coros = [
                    self._reconcile_one_bot(b, run_startup_catchup=False)
                    for b in bots
                    if b.status not in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}
                ]
                if coros:
                    await asyncio.gather(*coros, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Reconcile loop transient error (continuing 24/7): %s", exc)

    async def _market_fallback_loop(self) -> None:
        """24/7 Watchdog: polls REST ticker & L2 orderbook whenever WS disconnects or stalls >=8s."""
        while self._running:
            try:
                await asyncio.sleep(8)
                if not self.has_leader_lock:
                    continue
                now = datetime.now(timezone.utc)
                bots = await self.repo.list_bots(environment=self.active_env.value)
                ws_mgr = self.ws_managers.get(self.active_env)
                ws_down = ws_mgr is None or not ws_mgr.public_connected
                checked_syms: set[str] = set()
                adapter = await self.get_adapter(self.active_env)

                for bot in bots:
                    if bot.status in {BotStatus.STOPPED, BotStatus.PAUSED, BotStatus.CONTRACT_SIZE_HALTED} or bot.symbol in checked_syms:
                        continue
                    checked_syms.add(bot.symbol)
                    quote = self.quotes.get(bot.symbol)
                    quote_stale = quote is None or (now - quote.ts).total_seconds() >= 8.0
                    if not (quote_stale or ws_down):
                        continue
                    try:
                        fresh_quote = await fetch_live_ticker(adapter, bot.symbol)
                        try:
                            self.orderbooks[bot.symbol] = await adapter.get_l2_orderbook(bot.symbol)
                        except Exception:
                            pass
                        await self.handle_market_quote(fresh_quote, source_env=self.active_env)
                    except Exception as exc:
                        logger.warning("REST market fallback fetch failed for %s: %s", bot.symbol, exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Market fallback loop error (continuing 24/7): %s", exc)

    async def handle_orderbook(self, book: L2OrderBook) -> None:
        self.orderbooks[book.symbol] = book

    def _record_and_broadcast_quote(self, quote: MarketQuote, env: EnvironmentProfile) -> None:
        self.quotes_by_env[(env, quote.symbol)] = quote
        self.quotes[quote.symbol] = quote
        if not self.ui_subscribers:
            return
        payload = {
            "event": "market_quote",
            "data": {
                "environment": env.value,
                "symbol": quote.symbol,
                "ltp": decimal_str(quote.ltp),
                "mark_price": decimal_str(quote.mark_price),
                "best_bid": decimal_str(quote.best_bid),
                "best_ask": decimal_str(quote.best_ask),
                "funding_rate_8h": decimal_str(quote.funding_rate_8h),
                "ts": quote.ts.isoformat(),
            },
        }
        for q in list(self.ui_subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def _run_bot_quote_worker(self, bot_id: str) -> None:
        try:
            while self._running:
                latest_quote = self._pending_quotes.pop(bot_id, None)
                if latest_quote is None:
                    break
                await self._evaluate_bot_on_quote(bot_id, latest_quote)
        except asyncio.CancelledError:
            pass
        finally:
            if self._quote_workers.get(bot_id) is asyncio.current_task():
                self._quote_workers.pop(bot_id, None)
            # Re-spawn if a final quote arrived right as the loop exited
            if self._running and bot_id in self._pending_quotes and bot_id not in self._quote_workers:
                self._quote_workers[bot_id] = asyncio.create_task(
                    self._run_bot_quote_worker(bot_id), name=f"quote_worker_{bot_id}"
                )

    async def enqueue_market_quote(
        self, quote: MarketQuote, source_env: EnvironmentProfile | None = None
    ) -> None:
        """Non-blocking WS quote handler: coalesces latest quote per bot with zero WS reader stall."""
        env_key = source_env or self.active_env
        self._record_and_broadcast_quote(quote, env_key)
        try:
            bots = await self.repo.list_bots_fast(environment=env_key.value)
        except Exception:
            return
        for bot in bots:
            if bot.symbol != quote.symbol or bot.status in {BotStatus.PAUSED, BotStatus.STOPPED}:
                continue
            self._pending_quotes[bot.bot_id] = quote
            existing = self._quote_workers.get(bot.bot_id)
            if existing is None or existing.done():
                self._quote_workers[bot.bot_id] = asyncio.create_task(
                    self._run_bot_quote_worker(bot.bot_id), name=f"quote_worker_{bot.bot_id}"
                )

    async def handle_market_quote(
        self, quote: MarketQuote, source_env: EnvironmentProfile | None = None
    ) -> None:
        """Synchronous-await quote evaluator (used by REST watchdog and direct tests)."""
        env_key = source_env or self.active_env
        self._record_and_broadcast_quote(quote, env_key)
        try:
            bots = await self.repo.list_bots_fast(environment=env_key.value)
        except Exception as exc:
            logger.warning("Failed listing bots on quote %s: %s", quote.symbol, exc)
            return

        targets = [
            bot.bot_id
            for bot in bots
            if bot.symbol == quote.symbol and bot.status not in {BotStatus.PAUSED, BotStatus.STOPPED}
        ]
        if targets:
            await asyncio.gather(*(self._evaluate_bot_on_quote(bid, quote) for bid in targets), return_exceptions=True)

    async def handle_private_event(
        self, env: EnvironmentProfile, channel: str, payload: dict[str, Any], user_id: str | None = None
    ) -> None:
        uid = user_id or DEFAULT_ADMIN_USER_ID
        raw_items = payload.get("result")
        items: list[dict[str, Any]] = (
            raw_items if isinstance(raw_items, list) else ([raw_items] if isinstance(raw_items, dict) else [payload])
        )
        if channel == "user_trades":
            self.invalidate_wallet_cache(env, user_id=uid)
            for item in items:
                if isinstance(item, dict):
                    await self._process_exchange_fill(env, item, user_id=uid)
        elif channel == "orders":
            for item in items:
                if not isinstance(item, dict):
                    continue
                state = str(item.get("state", "")).lower()
                coid = str(item.get("client_order_id") or "")
                ex_oid = str(item.get("id") or "")
                if state in {"filled", "closed"}:
                    ord_rec = (
                        (await self.repo.get_order_by_client_id(coid, user_id=uid) if coid else None)
                        or (await self.repo.get_order_by_exchange_id(ex_oid, user_id=uid) if ex_oid else None)
                    )
                    if ord_rec and ord_rec.state != "closed":
                        self._schedule_debounced_reconcile(
                            ord_rec.bot_id, delay=1.5, watch_order_id=ord_rec.exchange_order_id, user_id=uid
                        )
        elif channel == "positions":
            self.invalidate_wallet_cache(env, user_id=uid)
            now_pos = datetime.now(timezone.utc)
            bots = await self.repo.list_bots_fast(environment=env.value, user_id=uid)
            by_pid = {
                b.product_id: b
                for b in bots
                if b.status not in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}
            }
            for item in items:
                if not isinstance(item, dict):
                    continue
                pid = int(item.get("product_id", -1))
                exch_size = max(0, int(Decimal(str(item.get("size", 0)))))
                if pid >= 0:
                    self._live_exch_size[(env, pid)] = (exch_size, now_pos)
                    self._user_live_exch_size[(uid, pid)] = (exch_size, now_pos)
                bot = by_pid.get(pid)
                if bot is None:
                    continue
                if exch_size != bot.exchange_net_position.net_contracts:
                    self._schedule_debounced_reconcile(
                        bot.bot_id, delay=1.0, expected_exch_size=exch_size, user_id=uid
                    )

    def _schedule_debounced_reconcile(
        self,
        bot_id: str,
        delay: float = 1.5,
        watch_order_id: str | None = None,
        expected_exch_size: int | None = None,
        user_id: str | None = None,
    ) -> None:
        existing = self._reconcile_debounce_tasks.get(bot_id)
        if existing and not existing.done():
            return

        async def _runner() -> None:
            try:
                await asyncio.sleep(delay)
                if not self._running or not self.has_leader_lock:
                    return
                latest = await self.repo.get_bot(bot_id, user_id=user_id)
                if not latest or latest.status in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}:
                    return
                if expected_exch_size is not None and latest.exchange_net_position.net_contracts == expected_exch_size:
                    return
                if watch_order_id and expected_exch_size is None:
                    rec = await self.repo.get_order_by_exchange_id(watch_order_id, user_id=latest.user_id)
                    if rec and rec.state == "closed":
                        return
                await self._trigger_bot_reconcile(bot_id)
            except asyncio.CancelledError:
                pass
            finally:
                if self._reconcile_debounce_tasks.get(bot_id) is asyncio.current_task():
                    self._reconcile_debounce_tasks.pop(bot_id, None)

        self._reconcile_debounce_tasks[bot_id] = asyncio.create_task(
            _runner(), name=f"debounced_reconcile_{bot_id}"
        )

    async def _trigger_bot_reconcile(self, bot_id: str) -> None:
        bot = await self.repo.get_bot(bot_id)
        if not bot or bot.status in {BotStatus.STOPPED, BotStatus.CONTRACT_SIZE_HALTED}:
            return
        await self._reconcile_one_bot(bot, run_startup_catchup=False)

    async def _process_exchange_fill(
        self, env: EnvironmentProfile, fill: dict[str, Any], user_id: str | None = None
    ) -> None:
        uid = user_id or DEFAULT_ADMIN_USER_ID
        meta = fill.get("meta_data") if isinstance(fill.get("meta_data"), dict) else {}
        coid = str(fill.get("client_order_id") or meta.get("client_order_id") or "")
        ex_oid = str(fill.get("order_id") or "")
        order_rec = (
            (await self.repo.get_order_by_client_id(coid, user_id=uid) if coid else None)
            or (await self.repo.get_order_by_exchange_id(ex_oid, user_id=uid) if ex_oid else None)
        )
        if not order_rec:
            bots = await self.repo.list_bots(environment=env.value, user_id=uid)
            matched_bot = None
            if coid.startswith("b1_"):
                matched_bot = next((b for b in bots if coid.startswith(bot_order_prefix(b.bot_id))), None)
            elif fill.get("product_id") is not None:
                try:
                    f_pid = int(fill.get("product_id"))
                    matched_bot = next(
                        (b for b in bots if b.product_id == f_pid and b.status != BotStatus.STOPPED),
                        None,
                    )
                except Exception:
                    matched_bot = None
            if matched_bot is not None:
                async with self._get_bot_lock(matched_bot.bot_id):
                    order_rec = (
                        (await self.repo.get_order_by_client_id(coid, user_id=uid) if coid else None)
                        or (await self.repo.get_order_by_exchange_id(ex_oid, user_id=uid) if ex_oid else None)
                    )
                    if order_rec is not None:
                        bot = await self.repo.get_bot(matched_bot.bot_id, user_id=uid)
                        product = self.products.get(matched_bot.symbol)
                        if bot and product:
                            open_lots = await self.repo.list_lots(bot.bot_id, only_open=True, user_id=bot.user_id)
                            filled_now = await self._process_exchange_fill_locked(
                                env, fill, bot, open_lots, order_rec, product
                            )
                            await self.repo.save_bot(bot)
                            if filled_now:
                                self._schedule_debounced_reconcile(bot.bot_id, delay=0.5, user_id=bot.user_id)
                            return
                if coid.startswith("b1_"):
                    self._schedule_debounced_reconcile(matched_bot.bot_id, delay=0.5, user_id=uid)
            return

        bot = await self.repo.get_bot(order_rec.bot_id, user_id=order_rec.user_id)
        product = self.products.get(order_rec.symbol)
        if not bot or not product:
            return

        async with self._get_bot_lock(bot.bot_id):
            open_lots = await self.repo.list_lots(bot.bot_id, only_open=True, user_id=bot.user_id)
            filled_now = await self._process_exchange_fill_locked(env, fill, bot, open_lots, order_rec, product)
            await self.repo.save_bot(bot)
            if filled_now and bot.status != BotStatus.STOPPED:
                try:
                    adapter = await self.get_adapter(bot.environment, user_id=bot.user_id)
                    quote_live = (
                        self.quotes_by_env.get((bot.environment, bot.symbol))
                        or self.quotes.get(bot.symbol)
                        or MarketQuote(
                            symbol=bot.symbol,
                            ltp=bot.center_point_usd,
                            mark_price=bot.center_point_usd,
                            best_bid=bot.center_point_usd,
                            best_ask=bot.center_point_usd,
                        )
                    )
                    raw_open_orders, (avail_inr, _), pos_res = await asyncio.gather(
                        adapter.get_open_orders(product_id=bot.product_id),
                        self.get_cached_wallet_balance_inr(bot.environment, adapter, force=True, user_id=bot.user_id),
                        adapter.get_position(product_id=bot.product_id),
                    )
                    open_orders = [
                        o
                        for o in raw_open_orders
                        if o.get("product_id") is None or int(o["product_id"]) == bot.product_id
                    ]
                    local_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
                    if pos_res is not None:
                        exch_size = max(0, int(Decimal(str(pos_res.get("size", 0)))))
                        self._live_exch_size[(bot.environment, bot.product_id)] = (exch_size, datetime.now(timezone.utc))
                        self._user_live_exch_size[(bot.user_id, bot.product_id)] = (exch_size, datetime.now(timezone.utc))
                        total_held = exch_size
                    else:
                        total_held = local_held
                    allow_buys = (
                        bot.status not in {BotStatus.PAUSED, BotStatus.CONTRACT_SIZE_HALTED, BotStatus.STOPPED, BotStatus.UPPER_LIMIT_SELL_ONLY}
                        and (bot.max_buy_price_usd is None or quote_live.ltp <= bot.max_buy_price_usd)
                    )

                    async def _post_fill_fresh_wallet() -> Decimal:
                        try:
                            av, _ = await self.get_cached_wallet_balance_inr(
                                bot.environment, adapter, force=True, user_id=bot.user_id
                            )
                            bot.margin_state_inr.wallet_available_inr = av
                            return av
                        except Exception:
                            return bot.margin_state_inr.wallet_available_inr

                    grid_res = await sync_sliding_grid_with_exchange(
                        bot=bot,
                        open_lots=open_lots,
                        repo=self.repo,
                        adapter=adapter,
                        product=product,
                        quote=quote_live,
                        book=self.orderbooks.get(bot.symbol),
                        exchange_open_orders=open_orders,
                        exch_long_qty=total_held,
                        wallet_avail_inr=avail_inr,
                        now=datetime.now(timezone.utc),
                        allow_buys=allow_buys,
                        force_sell_first=False,
                        immediate_fill_cb=lambda f, o: self._process_exchange_fill_locked(
                            bot.environment, f, bot, open_lots, o, product
                        ),
                        wallet_lock=self.wallet_margin_lock,
                        fresh_wallet_cb=_post_fill_fresh_wallet,
                        allow_crossing=False,
                    )
                    await self.repo.save_bot(bot)
                    if grid_res["needs_reconcile"] or grid_res["any_fill"] or (pos_res is not None and total_held != local_held):
                        self._schedule_debounced_reconcile(bot.bot_id, delay=0.2, user_id=bot.user_id)
                except Exception as exc:
                    logger.warning("Post-fill 5x5 grid shift warning for %s: %s", bot.bot_id, exc)

    async def _process_exchange_fill_locked(
        self,
        env: EnvironmentProfile,
        fill: dict[str, Any],
        bot: BotDocument,
        open_lots: list[PositionLot],
        order_rec: OrderRecord | None,
        product: ProductSpec,
    ) -> bool:
        meta = fill.get("meta_data") if isinstance(fill.get("meta_data"), dict) else {}
        coid = str(fill.get("client_order_id") or meta.get("client_order_id") or "")
        ex_oid = str(fill.get("order_id") or "")
        if order_rec is None:
            order_rec = (
                (await self.repo.get_order_by_client_id(coid, user_id=bot.user_id) if coid else None)
                or (await self.repo.get_order_by_exchange_id(ex_oid, user_id=bot.user_id) if ex_oid else None)
            )
        if not order_rec or (order_rec.state == "closed" and order_rec.unfilled_size == 0):
            return False

        now = datetime.now(timezone.utc)
        fid = str(fill.get("fill_id") or fill.get("id") or uuid4().hex)
        side = str(fill.get("side", order_rec.side.value)).lower()
        qty = int(Decimal(str(fill.get("size", 0))))
        px = to_decimal(fill.get("price"))
        fee_inr, gst_inr = extract_fill_fee_gst_inr(
            fill, inr_rate=bot.inr_conversion_rate, gst_rate=bot.strategy_config.gst_rate
        )
        if qty <= 0 or px <= ZERO or side not in {"buy", "sell"}:
            return False

        recorded = await self.repo.record_trade_if_new(
            TradeFill(
                fill_id=fid,
                bot_id=bot.bot_id,
                user_id=bot.user_id,
                lot_id=order_rec.lot_id,
                client_order_id=coid or order_rec.client_order_id,
                exchange_order_id=ex_oid or order_rec.exchange_order_id or "",
                environment=env,
                symbol=bot.symbol,
                side=OrderSide(side),
                price_usd=px,
                size=qty,
                role="maker" if str(fill.get("role", "maker")).lower() == "maker" else "taker",
                fee_inr=fee_inr,
                gst_inr=gst_inr,
            )
        )
        if not recorded:
            return False

        self.invalidate_wallet_cache(env, user_id=bot.user_id)
        quote = self.quotes.get(bot.symbol) or MarketQuote(
            symbol=bot.symbol, ltp=px, mark_price=px, best_bid=px, best_ask=px
        )
        order_rec.unfilled_size = max(0, order_rec.unfilled_size - qty)
        is_partial = order_rec.unfilled_size > 0
        order_rec.state = "open" if is_partial else "closed"
        await self.repo.save_order(order_rec)

        if side == "buy":
            lot, ep = apply_buy_fill(
                bot, open_lots, px, qty, fee_inr, gst_inr, product, quote,
                order_rec.exchange_order_id, coid or order_rec.client_order_id, now, is_partial=is_partial
            )
            await self.repo.save_lot(lot)
            await self.repo.add_execution_point(ep)
            await self.broadcast(
                {
                    "event": "lot_added",
                    "data": {
                        "bot_id": bot.bot_id,
                        "user_id": bot.user_id,
                        "lot_id": lot.lot_id,
                        "entry_price": decimal_str(px),
                    },
                },
                user_id=bot.user_id,
            )
            return True

        mod_lots, ep = apply_recorded_grid_sell_fill(
            bot,
            open_lots,
            px,
            qty,
            fee_inr,
            gst_inr,
            product,
            now,
            is_partial=is_partial,
            order_id=ex_oid or order_rec.exchange_order_id,
            client_order_id=coid or order_rec.client_order_id,
        )
        for l in mod_lots:
            await self.repo.save_lot(l)
        await self.repo.add_execution_point(ep)
        await self.repo.add_pnl_entry(
            {
                "event_id": f"pnl_{uuid4().hex[:10]}",
                "bot_id": bot.bot_id,
                "user_id": bot.user_id,
                "lot_id": ep.lot_id,
                "environment": bot.environment.value,
                "symbol": bot.symbol,
                "event_type": "LOT_PROFIT_CLOSE",
                "net_amount_inr": ep.net_pnl_inr or ZERO,
                "fee_inr": fee_inr,
                "gst_inr": gst_inr,
            }
        )
        self._account_cache.pop(bot.environment, None)
        self._user_account_cache.pop(bot.user_id, None)
        await self.broadcast(
            {
                "event": "lot_subtracted_profit",
                "data": {
                    "bot_id": bot.bot_id,
                    "user_id": bot.user_id,
                    "lot_id": ep.lot_id,
                    "exit_price": decimal_str(px),
                    "net_pnl_inr": decimal_str(ep.net_pnl_inr),
                },
            },
            user_id=bot.user_id,
        )
        return True

    def _grid_needs_exchange_sync(
        self,
        bot: BotDocument,
        open_lots: list[PositionLot],
        quote: MarketQuote,
        allow_buys: bool,
        force_sell_first: bool,
        wallet_avail: Decimal,
        product: ProductSpec,
    ) -> bool:
        total_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)

        if any(s.state == "pending" for s in bot.active_buy_orders):
            return True
        for s in bot.active_sell_orders:
            if s.state == "pending":
                return True
            if s.state == "queued_band" and is_within_delta_price_band(
                max(quote.mark_price, quote.best_bid), s.target_price_usd
            ):
                return True

        if total_held > 0 and not bot.active_sell_orders:
            if "EXTERNAL_REDUCE_ONLY" not in (bot.last_safeguard_reason or ""):
                return True
            now_utc = datetime.now(timezone.utc)
            last_try = self._ro_lock_retry_ts.get(bot.bot_id)
            if last_try is None or (now_utc - last_try).total_seconds() >= 15.0:
                self._ro_lock_retry_ts[bot.bot_id] = now_utc
                return True
        if total_held == 0 and bot.active_sell_orders:
            return True
        if not allow_buys and bot.active_buy_orders:
            return True
        if force_sell_first:
            return True
        if bot.active_sell_orders and quote.best_bid >= bot.active_sell_orders[0].target_price_usd:
            return True
        if allow_buys and bot.active_buy_orders and quote.best_ask <= bot.active_buy_orders[0].target_price_usd:
            return True
        if allow_buys and not bot.active_buy_orders:
            if compute_usable_inr_budget(bot, wallet_avail) > Decimal("1"):
                return True
        return False

    async def _evaluate_bot_on_quote(self, bot_id: str, quote: MarketQuote) -> None:
        if not self.has_leader_lock:
            return
        try:
            async with self._get_bot_lock(bot_id):
                bot = await self.repo.get_bot(bot_id)
                if not bot or bot.status in {BotStatus.PAUSED, BotStatus.CONTRACT_SIZE_HALTED, BotStatus.STOPPED}:
                    return
                product = self.products.get(bot.symbol)
                if not product:
                    return
                adapter = await self.get_adapter(bot.environment, user_id=bot.user_id)
                open_lots = await self.repo.list_lots(bot_id, only_open=True, user_id=bot.user_id)
                book = self.orderbooks.get(bot.symbol)
                now = datetime.now(timezone.utc)

                if await ensure_bot_contract_size_safe(bot, open_lots, self.repo, adapter, product, now):
                    await self.broadcast(
                        {
                            "event": "bot_status_changed",
                            "data": {
                                "bot_id": bot.bot_id,
                                "user_id": bot.user_id,
                                "status": BotStatus.CONTRACT_SIZE_HALTED.value,
                            },
                        },
                        user_id=bot.user_id,
                    )
                    return

                try:
                    wallet_avail, _ = await self.get_cached_wallet_balance_inr(
                        bot.environment, adapter, user_id=bot.user_id
                    )
                except Exception:
                    wallet_avail = bot.margin_state_inr.wallet_available_inr
                bot.margin_state_inr.wallet_available_inr = wallet_avail
                bot.last_observed_ltp_usd = quote.ltp
                bot.last_best_bid_usd = quote.best_bid
                bot.last_best_ask_usd = quote.best_ask

                plan = evaluate_tick_actions(bot, open_lots, quote, book, product, wallet_avail, now)
                if plan.new_status == BotStatus.WAITING_TRIGGER:
                    self.repo.touch_bot_quote_in_mem(
                        bot.bot_id, quote.ltp, quote.best_bid, quote.best_ask, wallet_avail
                    )
                    return

                prev_status = bot.status
                prev_reason = bot.last_safeguard_reason
                prev_exhausted = bot.margin_state_inr.funds_exhausted
                promoted = False
                if plan.promote_center_to is not None:
                    prev_c = bot.center_point_usd
                    bot.center_point_usd = plan.promote_center_to
                    shift_window_on_flat_rally_step(
                        bot, prev_c, bot.center_point_usd, open_lots, product
                    )
                    bot.next_buy_price_usd = compute_next_buy_price(bot, open_lots, product.tick_size)
                    bot.next_sell_price_usd = compute_next_sell_price(bot, open_lots, product)
                    await self.repo.add_execution_point(
                        ExecutionPoint(
                            event_id=f"exec_{uuid4().hex[:10]}",
                            bot_id=bot.bot_id,
                            user_id=bot.user_id,
                            action=plan.promote_action_type or "RALLY_TRAIL",
                            net_contracts_after=bot.exchange_net_position.net_contracts,
                            execution_price_usd=quote.ltp,
                            prev_center_usd=prev_c,
                            new_center_usd=bot.center_point_usd,
                            next_buy_after_usd=bot.next_buy_price_usd,
                            next_sell_after_usd=bot.next_sell_price_usd,
                            executed_at=now,
                        )
                    )
                    promoted = True

                allow_buys = not (
                    plan.cancel_active_buy
                    or (
                        plan.safeguard_verdict is not None
                        and not plan.safeguard_verdict.allowed
                        and plan.safeguard_verdict.reason
                        in {
                            "ABOVE_UPPER_BUY_LIMIT",
                            "MAX_OPEN_LOTS_REACHED",
                        }
                    )
                )
                force_sell_first = (
                    plan.grid_sell_intent is not None
                    and (
                        not plan.grid_sell_intent.is_resting_placement
                        or not bot.active_sell_orders
                        or bot.active_sell_orders[0].state != "open"
                    )
                )
                needs_sync = (
                    promoted
                    or force_sell_first
                    or plan.cancel_active_sell
                    or self._grid_needs_exchange_sync(
                        bot, open_lots, quote, allow_buys, force_sell_first, wallet_avail, product
                    )
                )
                if needs_sync:
                    raw_oo_res, pos_res = await asyncio.gather(
                        adapter.get_open_orders(product_id=bot.product_id),
                        adapter.get_position(product_id=bot.product_id),
                    )
                    open_orders = [
                        o
                        for o in raw_oo_res
                        if o.get("product_id") is None or int(o["product_id"]) == bot.product_id
                    ]
                    local_held = sum(l.remaining_contracts for l in open_lots if l.remaining_contracts > 0)
                    if pos_res is not None:
                        total_held = max(0, int(Decimal(str(pos_res.get("size", 0)))))
                        self._live_exch_size[(bot.environment, bot.product_id)] = (total_held, now)
                    else:
                        total_held = local_held

                    # Hard position-drift & disappeared-order gate: if Delta's live position changed
                    # OR a previously open resting order vanished from Delta's order book, a fill just
                    # occurred (before WS/15s reconcile processed it). ALWAYS reconcile FIRST so C shifts
                    # cleanly — NEVER silently re-place the vanished rung at the same price!
                    live_open_oids = {str(o.get("id") or "") for o in open_orders if o.get("id")}
                    live_open_coids = {
                        str(o.get("client_order_id") or "") for o in open_orders if o.get("client_order_id")
                    }
                    disappeared_open_slot = any(
                        s.state == "open"
                        and (
                            (s.exchange_order_id and s.exchange_order_id not in live_open_oids)
                            or (not s.exchange_order_id and s.client_order_id and s.client_order_id not in live_open_coids)
                        )
                        for s in (list(bot.active_buy_orders) + list(bot.active_sell_orders))
                    )
                    if (pos_res is not None and total_held != local_held) or disappeared_open_slot:
                        bot.updated_at = now
                        await self.repo.save_bot(bot)
                        await reconcile_bot_with_exchange(
                            bot, self.repo, adapter, product, run_startup_catchup=False
                        )
                        return

                    async def _fresh_wallet() -> Decimal:
                        try:
                            av, _ = await self.get_cached_wallet_balance_inr(
                                bot.environment, adapter, force=True, user_id=bot.user_id
                            )
                            bot.margin_state_inr.wallet_available_inr = av
                            return av
                        except Exception:
                            return bot.margin_state_inr.wallet_available_inr

                    grid_res = await sync_sliding_grid_with_exchange(
                        bot=bot,
                        open_lots=open_lots,
                        repo=self.repo,
                        adapter=adapter,
                        product=product,
                        quote=quote,
                        book=book,
                        exchange_open_orders=open_orders,
                        exch_long_qty=total_held,
                        wallet_avail_inr=wallet_avail,
                        now=now,
                        allow_buys=allow_buys,
                        force_sell_first=force_sell_first,
                        immediate_fill_cb=lambda f, o: self._process_exchange_fill_locked(
                            bot.environment, f, bot, open_lots, o, product
                        ),
                        wallet_lock=self.wallet_margin_lock,
                        fresh_wallet_cb=_fresh_wallet,
                    )
                    if grid_res.get("needs_reconcile"):
                        await self.repo.save_bot(bot)
                        await reconcile_bot_with_exchange(
                            bot, self.repo, adapter, product, run_startup_catchup=False
                        )
                    elif grid_res["any_fill"]:
                        raw_oo_after, avail_after, pos_after = await asyncio.gather(
                            adapter.get_open_orders(product_id=bot.product_id),
                            _fresh_wallet(),
                            adapter.get_position(product_id=bot.product_id),
                        )
                        open_orders_after = [
                            o
                            for o in raw_oo_after
                            if o.get("product_id") is None or int(o["product_id"]) == bot.product_id
                        ]
                        lots_after = await self.repo.list_lots(bot_id, only_open=True)
                        held_after = (
                            max(0, int(Decimal(str(pos_after.get("size", 0)))))
                            if pos_after is not None
                            else sum(l.remaining_contracts for l in lots_after if l.remaining_contracts > 0)
                        )
                        await sync_sliding_grid_with_exchange(
                            bot=bot,
                            open_lots=lots_after,
                            repo=self.repo,
                            adapter=adapter,
                            product=product,
                            quote=quote,
                            book=book,
                            exchange_open_orders=open_orders_after,
                            exch_long_qty=held_after,
                            wallet_avail_inr=avail_after,
                            now=now,
                            allow_buys=allow_buys,
                            force_sell_first=False,
                            wallet_lock=self.wallet_margin_lock,
                            fresh_wallet_cb=_fresh_wallet,
                            allow_crossing=False,
                        )
                    if grid_res["funds_exhausted"] and not bot.active_buy_orders:
                        plan.funds_exhausted = True
                        plan.new_status = BotStatus.FUNDS_EXHAUSTED_HOLDING
                    if not grid_res["any_fill"] and bot.status != BotStatus.PAUSED:
                        bot.status = plan.new_status
                elif bot.status != BotStatus.PAUSED:
                    bot.status = plan.new_status

                bot.margin_state_inr.funds_exhausted = plan.funds_exhausted
                if plan.safeguard_verdict and not plan.safeguard_verdict.allowed:
                    bot.last_safeguard_reason = plan.safeguard_verdict.reason
                elif (
                    not plan.funds_exhausted
                    and bot.status != BotStatus.PAUSED
                    and "EXTERNAL_REDUCE_ONLY" not in (bot.last_safeguard_reason or "")
                ):
                    bot.last_safeguard_reason = None

                state_changed = (
                    needs_sync
                    or promoted
                    or bot.status != prev_status
                    or bot.last_safeguard_reason != prev_reason
                    or bot.margin_state_inr.funds_exhausted != prev_exhausted
                )
                if state_changed:
                    bot.updated_at = now
                    await self.repo.save_bot(bot)
                else:
                    self.repo.touch_bot_quote_in_mem(
                        bot.bot_id, quote.ltp, quote.best_bid, quote.best_ask, wallet_avail
                    )
        except Exception as exc:
            logger.warning("Evaluate tick exception for %s: %s", bot_id, exc)

    async def notify_alert(self, severity: str, category: str, bot_id: str | None, message: str) -> None:
        try:
            await self.repo.log_event(
                SystemEvent(
                    event_id=f"evt_{uuid4().hex[:10]}",
                    severity=severity,  # type: ignore[arg-type]
                    category=category,
                    bot_id=bot_id,
                    message=message,
                )
            )
        except Exception:
            pass
        if severity == "CRITICAL" and (settings.telegram_bot_token and settings.telegram_chat_id):
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post(
                        f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                        json={
                            "chat_id": settings.telegram_chat_id,
                            "text": f"[Bot_1 {severity}] {category} ({bot_id or 'SYSTEM'}): {message}",
                        },
                    )
            except Exception:
                pass

    async def broadcast(self, event: dict[str, Any], user_id: str | None = None) -> None:
        if not self.ui_subscribers:
            return
        target_uid = user_id or (event.get("data", {}).get("user_id") if isinstance(event.get("data"), dict) else None)
        for queue in list(self.ui_subscribers):
            if target_uid and self.ui_subscriber_users.get(queue) and self.ui_subscriber_users.get(queue) != target_uid:
                continue
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass
