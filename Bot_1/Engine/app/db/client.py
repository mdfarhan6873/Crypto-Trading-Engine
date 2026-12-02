"""Async Docker Redis client, Decimal JSON serialization helpers, and distributed leader lock."""

from __future__ import annotations

import json
import time
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import redis.asyncio as aioredis

from app.config import settings


def serialize_for_store(value: Any) -> Any:
    """Recursively convert Decimal, datetime, Enum, and Pydantic models to JSON-safe values."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [serialize_for_store(v) for v in value]
    if isinstance(value, dict):
        return {k: serialize_for_store(v) for k, v in value.items()}
    if hasattr(value, "model_dump"):
        return serialize_for_store(value.model_dump())
    if hasattr(value, "value") and not isinstance(value, (str, bytes)):
        return value.value
    return value


def dumps_json(value: Any) -> str:
    """Serialize any domain object or dict cleanly with Decimal fidelity."""
    return json.dumps(serialize_for_store(value), separators=(",", ":"))


def loads_json(raw: str | bytes | None) -> Any:
    """Parse JSON string/bytes safely."""
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def mask_redis_url(url: str) -> str:
    """Hide credentials if present in Redis URL for diagnostics display."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 6380
        db = parsed.path.lstrip("/") or "0"
        scheme = parsed.scheme or "redis"
        return f"{scheme}://{host}:{port}/{db}"
    except Exception:
        return "redis://127.0.0.1:6380/0"


class RedisManager:
    """Manages Docker Redis connection lifecycle, key prefixing, and distributed leader lock."""

    def __init__(self, url: str | None = None, prefix: str | None = None) -> None:
        self.url = url if url is not None else settings.redis_url
        self.prefix = (prefix or settings.redis_prefix or "bot1").strip(":")
        self.client: aioredis.Redis | None = None
        self.instance_id = f"eng_{uuid4().hex[:8]}"
        self.connected = False
        self.last_error: str | None = None

    def key(self, *parts: str) -> str:
        return ":".join([self.prefix, *parts])

    async def connect(self) -> None:
        """Open async Redis client against Docker Redis."""
        if not self.url:
            self.connected = False
            self.last_error = "No Redis URL configured (in-memory mode)"
            return
        self.client = aioredis.from_url(
            self.url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
            health_check_interval=15,
        )
        await self.client.ping()
        self.connected = True
        self.last_error = None

    async def disconnect(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        self.client = None
        self.connected = False

    async def ping_diagnostics(self) -> dict[str, Any]:
        masked = mask_redis_url(self.url)
        if self.client is None:
            return {
                "connected": False,
                "latency_ms": None,
                "url": masked,
                "prefix": self.prefix,
                "error": self.last_error or "Not initialized",
            }
        t0 = time.perf_counter()
        try:
            await self.client.ping()
            latency = round((time.perf_counter() - t0) * 1000, 2)
            self.connected = True
            self.last_error = None
            return {
                "connected": True,
                "latency_ms": latency,
                "url": masked,
                "prefix": self.prefix,
                "error": None,
            }
        except Exception as exc:
            self.connected = False
            self.last_error = str(exc)
            return {
                "connected": False,
                "latency_ms": None,
                "url": masked,
                "prefix": self.prefix,
                "error": str(exc),
            }

    async def acquire_leader_lock(self, ttl_seconds: int = 15) -> bool:
        """Acquire renewable leader lock so two engine instances never double-trade."""
        if self.client is None or not self.connected:
            return True
        lock_key = self.key("leader_lock")
        try:
            acquired = await self.client.set(lock_key, self.instance_id, nx=True, ex=ttl_seconds)
            if acquired:
                return True
            holder = await self.client.get(lock_key)
            if holder == self.instance_id:
                await self.client.expire(lock_key, ttl_seconds)
                return True
            return False
        except Exception as exc:
            self.last_error = str(exc)
            return False

    async def renew_leader_lock(self, ttl_seconds: int = 15) -> bool:
        if self.client is None or not self.connected:
            return True
        lock_key = self.key("leader_lock")
        try:
            holder = await self.client.get(lock_key)
            if holder == self.instance_id:
                await self.client.expire(lock_key, ttl_seconds)
                return True
            return await self.acquire_leader_lock(ttl_seconds=ttl_seconds)
        except Exception:
            return False

    async def release_leader_lock(self) -> None:
        if self.client is None or not self.connected:
            return
        lock_key = self.key("leader_lock")
        try:
            holder = await self.client.get(lock_key)
            if holder == self.instance_id:
                await self.client.delete(lock_key)
        except Exception:
            pass
