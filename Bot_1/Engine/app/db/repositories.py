"""Ultra-fast Redis operational store with automatic in-memory fallback for unit tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.db.client import RedisManager, dumps_json, loads_json, serialize_for_store
from app.models.domain import (
    DEFAULT_ADMIN_USER_ID,
    BotDocument,
    EnvironmentProfile,
    ExecutionPoint,
    OrderRecord,
    PositionLot,
    ProductSpec,
    SystemEvent,
    TradeFill,
    UserAccount,
)
from app.utils.decimal_math import ZERO, to_decimal

# Keep short-lived idempotency & order-lookup keys bounded automatically in Redis
SEEN_FILL_TTL_SECONDS = 14 * 86400
ORDER_LOOKUP_TTL_SECONDS = 7 * 86400


class TradingRepository:
    """
    Ultra-fast state facade backed ONLY by Docker Redis (zero MongoDB).
    Stores live bot configs/rungs, encrypted credentials, and O(1) fill idempotency keys.
    Trade & order history live directly on Delta Exchange and are fetched on demand.
    """

    def __init__(self, redis: RedisManager | None = None) -> None:
        self.redis = redis
        self._mem_users: dict[str, dict[str, Any]] = {}
        self._mem_user_emails: dict[str, str] = {}
        self._mem_app_settings: dict[str, str] = {}
        self._mem_bot_owner: dict[str, str] = {}
        self._mem_bots: dict[str, dict[str, Any]] = {}
        self._mem_lots: dict[str, dict[str, Any]] = {}
        self._mem_execs: list[dict[str, Any]] = []
        self._mem_orders: dict[str, dict[str, Any]] = {}
        self._mem_orders_by_eid: dict[str, str] = {}
        self._mem_trades: dict[str, dict[str, Any]] = {}
        self._mem_pnl_by_user: dict[str, list[dict[str, Any]]] = {}
        self._pnl_hydrated_users: set[str] = set()
        self._mem_events: list[dict[str, Any]] = []
        self._mem_products: dict[str, dict[str, Any]] = {}
        self._mem_credentials: dict[tuple[str, str], dict[str, Any]] = {}
        self._mem_backtests: list[dict[str, Any]] = []

    @property
    def _use_redis(self) -> bool:
        return self.redis is not None and self.redis.client is not None and self.redis.connected

    def _ukey(self, user_id: str | None, *parts: str) -> str:
        assert self.redis is not None
        uid = (user_id or DEFAULT_ADMIN_USER_ID).strip() or DEFAULT_ADMIN_USER_ID
        return self.redis.key("u", uid, *parts)

    async def _resolve_bot_owner(self, bot_id: str) -> str:
        cached = self._mem_bot_owner.get(bot_id)
        if cached:
            return cached
        bot_doc = self._mem_bots.get(bot_id)
        if bot_doc and bot_doc.get("user_id"):
            uid = str(bot_doc["user_id"])
            self._mem_bot_owner[bot_id] = uid
            return uid
        if self._use_redis:
            assert self.redis and self.redis.client
            uid = await self.redis.client.hget(self.redis.key("bot_owner"), bot_id)
            if uid:
                self._mem_bot_owner[bot_id] = uid
                return uid
        return DEFAULT_ADMIN_USER_ID

    # --- Multi-User Accounts & App Settings ---
    async def save_user(self, user: UserAccount) -> None:
        email_norm = user.email.strip().lower()
        user_copy = user.model_copy(update={"email": email_norm})
        payload_dict = serialize_for_store(user_copy.model_dump())
        self._mem_users[user.user_id] = payload_dict
        self._mem_user_emails[email_norm] = user.user_id
        if self._use_redis:
            assert self.redis and self.redis.client
            await self.redis.client.hset(self.redis.key("users"), user.user_id, dumps_json(payload_dict))
            await self.redis.client.hset(self.redis.key("user_emails"), email_norm, user.user_id)

    async def get_user(self, user_id: str) -> UserAccount | None:
        doc = self._mem_users.get(user_id)
        if doc:
            return UserAccount(**doc)
        if self._use_redis:
            assert self.redis and self.redis.client
            raw = await self.redis.client.hget(self.redis.key("users"), user_id)
            if raw:
                loaded = loads_json(raw)
                if loaded:
                    self._mem_users[user_id] = loaded
                    if loaded.get("email"):
                        self._mem_user_emails[str(loaded["email"]).lower()] = user_id
                    return UserAccount(**loaded)
        return None

    async def get_user_by_email(self, email: str) -> UserAccount | None:
        email_norm = email.strip().lower()
        uid = self._mem_user_emails.get(email_norm)
        if not uid and self._use_redis:
            assert self.redis and self.redis.client
            uid = await self.redis.client.hget(self.redis.key("user_emails"), email_norm)
            if uid:
                self._mem_user_emails[email_norm] = uid
        if not uid:
            return None
        return await self.get_user(uid)

    async def list_users(self) -> list[UserAccount]:
        if self._use_redis:
            assert self.redis and self.redis.client
            raw_map = await self.redis.client.hgetall(self.redis.key("users"))
            for uid, raw in raw_map.items():
                doc = loads_json(raw)
                if doc:
                    self._mem_users[uid] = doc
                    if doc.get("email"):
                        self._mem_user_emails[str(doc["email"]).lower()] = uid
        users = [UserAccount(**d) for d in self._mem_users.values()]
        return sorted(users, key=lambda u: u.created_at)

    async def count_users(self) -> int:
        if self._use_redis:
            assert self.redis and self.redis.client
            return int(await self.redis.client.hlen(self.redis.key("users")))
        return len(self._mem_users)

    async def set_app_setting(self, key: str, value: str) -> None:
        self._mem_app_settings[key] = value
        if self._use_redis:
            assert self.redis and self.redis.client
            await self.redis.client.hset(self.redis.key("app_settings"), key, value)

    async def get_app_setting(self, key: str) -> str | None:
        if key in self._mem_app_settings:
            return self._mem_app_settings[key]
        if self._use_redis:
            assert self.redis and self.redis.client
            val = await self.redis.client.hget(self.redis.key("app_settings"), key)
            if val is not None:
                self._mem_app_settings[key] = val
            return val
        return None

    async def migrate_legacy_to_admin(self, admin_user_id: str = DEFAULT_ADMIN_USER_ID) -> bool:
        """Idempotently migrate pre-multi-user Redis hashes (`bot1:bots`, lots, pnl_ledger, credentials) under Admin."""
        if not self._use_redis:
            return False
        assert self.redis and self.redis.client
        if await self.get_app_setting("migrated_v2"):
            return False

        client = self.redis.client
        migrated_any = False

        # 1. Migrate legacy bots hash (`bot1:bots`) & active lots (`bot1:lots:<bot_id>`)
        legacy_bots = await client.hgetall(self.redis.key("bots"))
        for bot_id, raw_bot in legacy_bots.items():
            doc = loads_json(raw_bot)
            if not doc:
                continue
            doc["user_id"] = admin_user_id
            await client.hset(self._ukey(admin_user_id, "bots"), bot_id, dumps_json(doc))
            await client.hset(self.redis.key("bot_owner"), bot_id, admin_user_id)
            self._mem_bots[bot_id] = doc
            self._mem_bot_owner[bot_id] = admin_user_id

            legacy_lots = await client.hgetall(self.redis.key("lots", bot_id))
            if legacy_lots:
                mapped_lots: dict[str, str] = {}
                for lot_id, raw_lot in legacy_lots.items():
                    ldoc = loads_json(raw_lot)
                    if ldoc:
                        ldoc["user_id"] = admin_user_id
                        mapped_lots[lot_id] = dumps_json(ldoc)
                        self._mem_lots[lot_id] = ldoc
                if mapped_lots:
                    await client.hset(self._ukey(admin_user_id, "lots", bot_id), mapping=mapped_lots)
            migrated_any = True

        # 2. Migrate legacy PnL ledger (`bot1:pnl_ledger`) if user ledger is empty
        user_pnl_key = self._ukey(admin_user_id, "pnl_ledger")
        if int(await client.llen(user_pnl_key)) == 0:
            legacy_pnl = await client.lrange(self.redis.key("pnl_ledger"), 0, 1999)
            if legacy_pnl:
                migrated_rows: list[str] = []
                for raw in legacy_pnl:
                    pdoc = loads_json(raw)
                    if pdoc:
                        pdoc["user_id"] = admin_user_id
                        migrated_rows.append(dumps_json(pdoc))
                if migrated_rows:
                    await client.rpush(user_pnl_key, *migrated_rows)
                    self._pnl_hydrated_users.discard(admin_user_id)
                    migrated_any = True

        # 3. Migrate legacy credentials (`bot1:credentials`) if user credentials are empty
        user_cred_key = self._ukey(admin_user_id, "credentials")
        if int(await client.hlen(user_cred_key)) == 0:
            legacy_creds = await client.hgetall(self.redis.key("credentials"))
            for env_key, raw_cred in legacy_creds.items():
                await client.hset(user_cred_key, env_key, raw_cred)
                migrated_any = True

        await self.set_app_setting("migrated_v2", admin_user_id)
        return migrated_any

    # --- Bots (Persisted in Docker Redis Hash `bot1:bots`) ---
    def touch_bot_quote_in_mem(
        self, bot_id: str, ltp: Any, best_bid: Any, best_ask: Any, wallet_avail: Any = None
    ) -> None:
        """Update live observed ticker fields in RAM with zero Redis write on idle ticks."""
        doc = self._mem_bots.get(bot_id)
        if not doc:
            return
        doc["last_observed_ltp_usd"] = str(ltp)
        doc["last_best_bid_usd"] = str(best_bid)
        doc["last_best_ask_usd"] = str(best_ask)
        if wallet_avail is not None and isinstance(doc.get("margin_state_inr"), dict):
            doc["margin_state_inr"]["wallet_available_inr"] = str(wallet_avail)

    async def save_bot(self, bot: BotDocument) -> None:
        uid = (bot.user_id or DEFAULT_ADMIN_USER_ID).strip() or DEFAULT_ADMIN_USER_ID
        payload_dict = serialize_for_store(bot.model_dump())
        self._mem_bots[bot.bot_id] = payload_dict
        self._mem_bot_owner[bot.bot_id] = uid
        if self._use_redis:
            assert self.redis and self.redis.client
            await self.redis.client.hset(self._ukey(uid, "bots"), bot.bot_id, dumps_json(payload_dict))
            await self.redis.client.hset(self.redis.key("bot_owner"), bot.bot_id, uid)

    async def get_bot(self, bot_id: str, user_id: str | None = None) -> BotDocument | None:
        if self._use_redis:
            assert self.redis and self.redis.client
            uid = user_id or await self._resolve_bot_owner(bot_id)
            raw = await self.redis.client.hget(self._ukey(uid, "bots"), bot_id)
            if raw:
                doc = loads_json(raw)
                self._mem_bots[bot_id] = doc
                self._mem_bot_owner[bot_id] = str(doc.get("user_id") or uid)
                bot_obj = BotDocument(**doc)
                if user_id and bot_obj.user_id != user_id:
                    return None
                return bot_obj
        doc = self._mem_bots.get(bot_id)
        if not doc:
            return None
        bot_obj = BotDocument(**doc)
        if user_id and bot_obj.user_id != user_id:
            return None
        return bot_obj

    async def list_bots(
        self, environment: str | None = None, user_id: str | None = None
    ) -> list[BotDocument]:
        if self._use_redis:
            assert self.redis and self.redis.client
            if user_id:
                target_uids = [user_id]
            else:
                users = await self.list_users()
                target_uids = list(dict.fromkeys([DEFAULT_ADMIN_USER_ID] + [u.user_id for u in users]))
            bots: list[BotDocument] = []
            for uid in target_uids:
                raw_map = await self.redis.client.hgetall(self._ukey(uid, "bots"))
                for bot_id, raw in raw_map.items():
                    doc = loads_json(raw)
                    if not doc:
                        continue
                    if environment and doc.get("environment") != environment:
                        continue
                    try:
                        bot_obj = BotDocument(**doc)
                    except Exception:
                        continue
                    self._mem_bots[bot_id] = doc
                    self._mem_bot_owner[bot_id] = bot_obj.user_id
                    bots.append(bot_obj)
            return sorted(bots, key=lambda b: b.created_at, reverse=True)

        bots = []
        for d in self._mem_bots.values():
            if environment and d.get("environment") != environment:
                continue
            owner = str(d.get("user_id") or DEFAULT_ADMIN_USER_ID)
            if user_id and owner != user_id:
                continue
            try:
                bots.append(BotDocument(**d))
            except Exception:
                continue
        return sorted(bots, key=lambda b: b.created_at, reverse=True)

    async def list_bots_fast(
        self, environment: str | None = None, user_id: str | None = None
    ) -> list[BotDocument]:
        """Return active bots from warm in-memory mirror with zero Redis network RTT on hot ticks."""
        if not self._mem_bots and self._use_redis:
            return await self.list_bots(environment=environment, user_id=user_id)
        bots = []
        for d in self._mem_bots.values():
            if environment and d.get("environment") != environment:
                continue
            owner = str(d.get("user_id") or DEFAULT_ADMIN_USER_ID)
            if user_id and owner != user_id:
                continue
            try:
                bots.append(BotDocument(**d))
            except Exception:
                continue
        return sorted(bots, key=lambda b: b.created_at, reverse=True)

    async def delete_bot(self, bot_id: str, purge_history: bool = False) -> bool:
        """Delete a bot and its operational state from Redis & memory."""
        uid = await self._resolve_bot_owner(bot_id)
        existed = bot_id in self._mem_bots
        self._mem_bots.pop(bot_id, None)
        self._mem_bot_owner.pop(bot_id, None)
        for lot_id in [k for k, v in self._mem_lots.items() if v.get("bot_id") == bot_id]:
            del self._mem_lots[lot_id]
        for coid in [k for k, v in self._mem_orders.items() if v.get("bot_id") == bot_id]:
            removed_ord = self._mem_orders.pop(coid, None)
            if removed_ord and removed_ord.get("exchange_order_id"):
                self._mem_orders_by_eid.pop(str(removed_ord["exchange_order_id"]), None)
        self._mem_execs = [e for e in self._mem_execs if e.get("bot_id") != bot_id]
        if purge_history:
            for tk in [k for k, v in self._mem_trades.items() if v.get("bot_id") == bot_id]:
                del self._mem_trades[tk]
            if uid in self._mem_pnl_by_user:
                self._mem_pnl_by_user[uid] = [p for p in self._mem_pnl_by_user[uid] if p.get("bot_id") != bot_id]

        if self._use_redis:
            assert self.redis and self.redis.client
            removed = await self.redis.client.hdel(self._ukey(uid, "bots"), bot_id)
            await self.redis.client.hdel(self.redis.key("bot_owner"), bot_id)
            await self.redis.client.delete(self._ukey(uid, "lots", bot_id))
            if purge_history:
                key = self._ukey(uid, "pnl_ledger")
                raw_rows = await self.redis.client.lrange(key, 0, 1999)
                kept_rows = []
                for raw in raw_rows:
                    doc = loads_json(raw)
                    if doc and doc.get("bot_id") != bot_id:
                        kept_rows.append(raw)
                await self.redis.client.delete(key)
                if kept_rows:
                    await self.redis.client.rpush(key, *kept_rows)
            existed = existed or bool(removed)
        return existed

    # --- Open Lots Operational Mirror (Redis Hash `bot1:u:<uid>:lots:<bot_id>`) ---
    async def save_lot(self, lot: PositionLot) -> None:
        uid = (lot.user_id or await self._resolve_bot_owner(lot.bot_id) or DEFAULT_ADMIN_USER_ID)
        payload_dict = serialize_for_store(lot.model_dump())
        payload_dict["user_id"] = uid
        self._mem_lots[lot.lot_id] = payload_dict
        if lot.remaining_contracts <= 0:
            # Keep RAM bounded cleanly over 24/7 weeks: keep at most 100 recently closed lots in memory
            closed_keys = [k for k, v in self._mem_lots.items() if int(v.get("remaining_contracts", 0)) <= 0]
            if len(closed_keys) > 100:
                for k in closed_keys[: len(closed_keys) - 100]:
                    self._mem_lots.pop(k, None)
        if self._use_redis:
            assert self.redis and self.redis.client
            lots_key = self._ukey(uid, "lots", lot.bot_id)
            if lot.remaining_contracts > 0:
                await self.redis.client.hset(lots_key, lot.lot_id, dumps_json(payload_dict))
            else:
                # Zero bloat: once lot is closed, remove from Redis active-lot hash cleanly
                await self.redis.client.hdel(lots_key, lot.lot_id)

    async def list_lots(
        self, bot_id: str, only_open: bool = False, user_id: str | None = None
    ) -> list[PositionLot]:
        uid = user_id or await self._resolve_bot_owner(bot_id)
        if self._use_redis:
            assert self.redis and self.redis.client
            raw_map = await self.redis.client.hgetall(self._ukey(uid, "lots", bot_id))
            lots: list[PositionLot] = []
            for lot_id, raw in raw_map.items():
                doc = loads_json(raw)
                if doc:
                    self._mem_lots[lot_id] = doc
                    if not only_open or int(doc.get("remaining_contracts", 0)) > 0:
                        lots.append(PositionLot(**doc))
            if not only_open:
                open_ids = {l.lot_id for l in lots}
                for d in self._mem_lots.values():
                    if d.get("bot_id") == bot_id and d.get("lot_id") not in open_ids:
                        lots.append(PositionLot(**d))
            return sorted(lots, key=lambda l: l.sequence_no)

        lots = [
            PositionLot(**d)
            for d in self._mem_lots.values()
            if d["bot_id"] == bot_id and (not only_open or d["remaining_contracts"] > 0)
        ]
        return sorted(lots, key=lambda l: l.sequence_no)

    # --- Bounded In-Memory Center (C) Session Timeline ---
    async def add_execution_point(self, point: ExecutionPoint) -> None:
        uid = point.user_id or await self._resolve_bot_owner(point.bot_id)
        payload_dict = serialize_for_store(point.model_dump())
        payload_dict["user_id"] = uid
        self._mem_execs.insert(0, payload_dict)
        if len(self._mem_execs) > 400:
            self._mem_execs = self._mem_execs[:400]

    async def list_execution_points(self, bot_id: str, limit: int = 200) -> list[ExecutionPoint]:
        items = [ExecutionPoint(**d) for d in self._mem_execs if d["bot_id"] == bot_id]
        return sorted(items, key=lambda e: e.executed_at, reverse=True)[:limit]

    # --- Orders O(1) Ephemeral Map (Redis TTL keys per user for WS/reconcile matching) ---
    async def save_order(self, order: OrderRecord) -> None:
        uid = order.user_id or await self._resolve_bot_owner(order.bot_id)
        payload_dict = serialize_for_store(order.model_dump())
        payload_dict["user_id"] = uid
        self._mem_orders[order.client_order_id] = payload_dict
        if order.exchange_order_id:
            self._mem_orders_by_eid[order.exchange_order_id] = order.client_order_id
        if len(self._mem_orders) > 2000:
            oldest_coid = next(iter(self._mem_orders))
            old_doc = self._mem_orders.pop(oldest_coid, None)
            if old_doc and old_doc.get("exchange_order_id"):
                self._mem_orders_by_eid.pop(str(old_doc["exchange_order_id"]), None)
        if self._use_redis:
            assert self.redis and self.redis.client
            pipe = self.redis.client.pipeline()
            pipe.set(
                self._ukey(uid, "order_coid", order.client_order_id),
                dumps_json(payload_dict),
                ex=ORDER_LOOKUP_TTL_SECONDS,
            )
            if order.exchange_order_id:
                pipe.set(
                    self._ukey(uid, "order_eid", order.exchange_order_id),
                    order.client_order_id,
                    ex=ORDER_LOOKUP_TTL_SECONDS,
                )
            await pipe.execute()

    async def get_order_by_client_id(
        self, client_order_id: str, user_id: str | None = None
    ) -> OrderRecord | None:
        doc = self._mem_orders.get(client_order_id)
        if doc and (not user_id or str(doc.get("user_id") or DEFAULT_ADMIN_USER_ID) == user_id):
            return OrderRecord(**doc)
        if self._use_redis:
            assert self.redis and self.redis.client
            uid = user_id or DEFAULT_ADMIN_USER_ID
            raw = await self.redis.client.get(self._ukey(uid, "order_coid", client_order_id))
            if raw:
                loaded = loads_json(raw)
                self._mem_orders[client_order_id] = loaded
                if loaded and loaded.get("exchange_order_id"):
                    self._mem_orders_by_eid[str(loaded["exchange_order_id"])] = client_order_id
                return OrderRecord(**loaded)
        return None

    async def get_order_by_exchange_id(
        self, exchange_order_id: str, user_id: str | None = None
    ) -> OrderRecord | None:
        if not exchange_order_id:
            return None
        mapped_coid = self._mem_orders_by_eid.get(exchange_order_id)
        if mapped_coid and mapped_coid in self._mem_orders:
            doc = self._mem_orders[mapped_coid]
            if not user_id or str(doc.get("user_id") or DEFAULT_ADMIN_USER_ID) == user_id:
                return OrderRecord(**doc)
        for doc in self._mem_orders.values():
            if doc.get("exchange_order_id") == exchange_order_id and (
                not user_id or str(doc.get("user_id") or DEFAULT_ADMIN_USER_ID) == user_id
            ):
                self._mem_orders_by_eid[exchange_order_id] = str(doc.get("client_order_id") or "")
                return OrderRecord(**doc)
        if self._use_redis:
            assert self.redis and self.redis.client
            uid = user_id or DEFAULT_ADMIN_USER_ID
            coid = await self.redis.client.get(self._ukey(uid, "order_eid", exchange_order_id))
            if coid:
                self._mem_orders_by_eid[exchange_order_id] = coid
                return await self.get_order_by_client_id(coid, user_id=uid)
        return None

    # --- Trades Idempotency (Atomic Redis SET NX EX per user, zero cross-user fill collision) ---
    async def record_trade_if_new(self, trade: TradeFill) -> bool:
        uid = trade.user_id or await self._resolve_bot_owner(trade.bot_id)
        key = f"{uid}:{trade.environment.value}:{trade.fill_id}"
        if self._use_redis:
            assert self.redis and self.redis.client
            claimed = await self.redis.client.set(
                self._ukey(uid, "fill_seen", f"{trade.environment.value}:{trade.fill_id}"),
                "1",
                nx=True,
                ex=SEEN_FILL_TTL_SECONDS,
            )
            if not claimed:
                return False
        else:
            if key in self._mem_trades:
                return False

        payload_dict = serialize_for_store(trade.model_dump())
        payload_dict["user_id"] = uid
        self._mem_trades[key] = payload_dict
        if len(self._mem_trades) > 1000:
            oldest_key = next(iter(self._mem_trades))
            del self._mem_trades[oldest_key]
        return True

    async def list_trades(
        self,
        bot_id: str | None = None,
        limit: int = 200,
        environment: str | None = None,
        user_id: str | None = None,
    ) -> list[TradeFill]:
        items = [
            TradeFill(**d)
            for d in self._mem_trades.values()
            if (not bot_id or d["bot_id"] == bot_id)
            and (not environment or d["environment"] == environment)
            and (not user_id or str(d.get("user_id") or DEFAULT_ADMIN_USER_ID) == user_id)
        ]
        return sorted(items, key=lambda t: t.executed_at, reverse=True)[:limit]

    # --- Bounded Rolling PnL Ledger per User (Redis List `bot1:u:<uid>:pnl_ledger`) ---
    async def _ensure_pnl_hydrated(self, user_id: str) -> None:
        uid = user_id or DEFAULT_ADMIN_USER_ID
        if uid in self._pnl_hydrated_users or not self._use_redis:
            return
        assert self.redis and self.redis.client
        raw_items = await self.redis.client.lrange(self._ukey(uid, "pnl_ledger"), 0, 1999)
        rows = self._mem_pnl_by_user.setdefault(uid, [])
        existing_ids = {str(d.get("event_id") or "") for d in rows if d.get("event_id")}
        for raw in raw_items:
            doc = loads_json(raw)
            if not doc:
                continue
            eid = str(doc.get("event_id") or "")
            if eid and eid in existing_ids:
                continue
            if eid:
                existing_ids.add(eid)
            rows.append(doc)
        if len(rows) > 2000:
            self._mem_pnl_by_user[uid] = rows[:2000]
        self._pnl_hydrated_users.add(uid)

    async def add_pnl_entry(self, entry: dict[str, Any]) -> None:
        entry.setdefault("recorded_at", datetime.now(timezone.utc))
        uid = str(
            entry.get("user_id")
            or (await self._resolve_bot_owner(str(entry["bot_id"])) if entry.get("bot_id") else None)
            or DEFAULT_ADMIN_USER_ID
        )
        entry["user_id"] = uid
        stored = serialize_for_store(entry)
        rows = self._mem_pnl_by_user.setdefault(uid, [])
        rows.insert(0, stored)
        if len(rows) > 2000:
            self._mem_pnl_by_user[uid] = rows[:2000]
        if self._use_redis:
            assert self.redis and self.redis.client
            key = self._ukey(uid, "pnl_ledger")
            pipe = self.redis.client.pipeline()
            pipe.lpush(key, dumps_json(stored))
            pipe.ltrim(key, 0, 1999)
            await pipe.execute()

    async def list_pnl_entries(
        self,
        bot_id: str | None = None,
        limit: int = 200,
        environment: str | None = None,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        uid = user_id or (await self._resolve_bot_owner(bot_id) if bot_id else DEFAULT_ADMIN_USER_ID)
        await self._ensure_pnl_hydrated(uid)
        rows = self._mem_pnl_by_user.get(uid, [])
        items = [
            d
            for d in rows
            if (not bot_id or d.get("bot_id") == bot_id) and (not environment or d.get("environment") == environment)
        ]
        return sorted(items, key=lambda x: str(x.get("recorded_at", "")), reverse=True)[:limit]

    async def sum_24h_net_pnl_inr(
        self,
        environment: str | None = None,
        cutoff: datetime | None = None,
        user_id: str | None = None,
    ) -> tuple[Decimal, int]:
        """Sum net realized profit/loss INR over the trailing 24-hour window for a user."""
        uid = user_id or DEFAULT_ADMIN_USER_ID
        eff_cutoff = cutoff or (datetime.now(timezone.utc) - timedelta(hours=24))
        entries = await self.list_pnl_entries(limit=2000, environment=environment, user_id=uid)
        total = ZERO
        count = 0
        for row in entries:
            raw_ts = row.get("recorded_at")
            if not raw_ts:
                continue
            try:
                dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if dt >= eff_cutoff:
                total += to_decimal(row.get("net_amount_inr"), ZERO)
                count += 1
        return total.quantize(Decimal("0.01")), count

    # --- Products Cache (Redis Hash `bot1:products`) ---
    async def upsert_products(self, products: list[ProductSpec]) -> None:
        if not products:
            return
        mapping: dict[str, str] = {}
        for p in products:
            doc = serialize_for_store(p.model_dump())
            self._mem_products[p.symbol] = doc
            if self._use_redis:
                mapping[p.symbol] = dumps_json(doc)
        if self._use_redis and mapping:
            assert self.redis and self.redis.client
            await self.redis.client.hset(self.redis.key("products"), mapping=mapping)

    async def list_products(self) -> list[ProductSpec]:
        if not self._mem_products and self._use_redis:
            assert self.redis and self.redis.client
            raw_map = await self.redis.client.hgetall(self.redis.key("products"))
            for sym, raw in raw_map.items():
                doc = loads_json(raw)
                if doc:
                    self._mem_products[sym] = doc
        return [ProductSpec(**d) for d in self._mem_products.values()]

    async def get_product(self, symbol: str) -> ProductSpec | None:
        doc = self._mem_products.get(symbol)
        if doc:
            return ProductSpec(**doc)
        if self._use_redis:
            assert self.redis and self.redis.client
            raw = await self.redis.client.hget(self.redis.key("products"), symbol)
            if raw:
                loaded = loads_json(raw)
                self._mem_products[symbol] = loaded
                return ProductSpec(**loaded)
        return None

    # --- Bounded System Events Ring ---
    async def log_event(self, event: SystemEvent) -> None:
        self._mem_events.insert(0, serialize_for_store(event.model_dump()))
        self._mem_events = self._mem_events[:200]

    async def list_events(
        self, bot_id: str | None = None, limit: int = 100, user_id: str | None = None
    ) -> list[SystemEvent]:
        items = [
            SystemEvent(**d)
            for d in self._mem_events
            if (not bot_id or d.get("bot_id") == bot_id)
            and (not user_id or d.get("user_id") is None or d.get("user_id") == user_id)
        ]
        return items[:limit]

    # --- Per-User Credentials (Persisted encrypted in Redis Hash `bot1:u:<uid>:credentials`) ---
    async def save_credentials(
        self,
        env: EnvironmentProfile,
        doc: dict[str, Any],
        user_id: str = DEFAULT_ADMIN_USER_ID,
    ) -> None:
        uid = (user_id or DEFAULT_ADMIN_USER_ID).strip() or DEFAULT_ADMIN_USER_ID
        payload_dict = serialize_for_store(doc)
        payload_dict["user_id"] = uid
        self._mem_credentials[(uid, env.value)] = payload_dict
        if self._use_redis:
            assert self.redis and self.redis.client
            await self.redis.client.hset(self._ukey(uid, "credentials"), env.value, dumps_json(payload_dict))

    async def get_credentials(
        self,
        env: EnvironmentProfile,
        user_id: str = DEFAULT_ADMIN_USER_ID,
    ) -> dict[str, Any] | None:
        uid = (user_id or DEFAULT_ADMIN_USER_ID).strip() or DEFAULT_ADMIN_USER_ID
        if self._use_redis:
            assert self.redis and self.redis.client
            raw = await self.redis.client.hget(self._ukey(uid, "credentials"), env.value)
            if raw:
                loaded = loads_json(raw)
                self._mem_credentials[(uid, env.value)] = loaded
                return loaded
        return self._mem_credentials.get((uid, env.value))

    async def save_backtest(self, result: dict[str, Any]) -> None:
        self._mem_backtests.insert(0, serialize_for_store({**result, "created_at": datetime.now(timezone.utc)}))
        self._mem_backtests = self._mem_backtests[:20]
