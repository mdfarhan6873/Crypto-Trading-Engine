"""FastAPI entrypoint managing Docker Redis lifecycle and BotOrchestrator."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    routes_auth,
    routes_bots,
    routes_markets,
    routes_settings,
    routes_system,
    routes_trades,
    ws_stream,
)
from app.config import settings
from app.core.orchestrator import BotOrchestrator
from app.db.client import RedisManager
from app.db.repositories import TradingRepository
from app.utils.logging import setup_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging(settings.log_level)
    redis = RedisManager()
    try:
        await redis.connect()
        if redis.connected:
            logger.info("Connected to Docker Redis at '%s'", redis.url)
    except Exception as exc:
        # Engine still runs using in-memory store & serves diagnostics if Docker Redis is down
        redis.last_error = str(exc)
        logger.warning("Docker Redis connection failed on startup (%s) — running in-memory fallback", exc)

    repo = TradingRepository(redis=redis)
    orchestrator = BotOrchestrator(redis=redis, repo=repo)

    app.state.redis = redis
    app.state.repo = repo
    app.state.orchestrator = orchestrator

    await orchestrator.start()
    try:
        yield
    finally:
        await orchestrator.shutdown()
        await redis.disconnect()


app = FastAPI(
    title="Bot_1 Delta India Quant Trading Engine",
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(routes_auth.router)
app.include_router(routes_system.router)
app.include_router(routes_markets.router)
app.include_router(routes_bots.router)
app.include_router(routes_trades.router)
app.include_router(routes_settings.router)
app.include_router(ws_stream.router)
