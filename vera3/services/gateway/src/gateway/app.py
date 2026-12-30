"""FastAPI приложение gateway. Минимальный API."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from vera_shared.voice_command_audio import AUDIO_MAX_BYTES

from gateway.claude import router as claude_router
from gateway.claude_session import router as claude_session_router
from gateway.config import get_settings
from gateway.events import router as events_router
from gateway.locations import router as locations_router
from gateway.nas_queue import router as nas_queue_router
from gateway.query import router as query_router
from gateway.voice import router as voice_router
from gateway.voice_command import router as voice_command_router
from gateway.voice_command_audio import AUDIO_UPLOAD_PATH
from gateway.voice_command_audio import router as voice_command_audio_router

log = logging.getLogger(__name__)

# Защита от 100MB JSON атаки. Реальные события: gmail max 32000 chars text
# (text_chunks.MAX_CONTENT_CHARS) +
# metadata ~ 50KB. 2MB более чем достаточно.
MAX_BODY_BYTES = int(os.environ.get("GATEWAY_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
_AUDIO_UPLOAD = re.compile(AUDIO_UPLOAD_PATH)


def body_limit(request: Request) -> int:
    # Клип голосовой просьбы — единственное тело больше 2 МБ; предел свой, 16 MiB.
    if request.method == "PUT" and _AUDIO_UPLOAD.match(request.url.path):
        return AUDIO_MAX_BYTES
    return MAX_BODY_BYTES


class MaxBodySizeMiddleware(BaseHTTPMiddleware):
    """Отвергает тело с Content-Length > `body_limit` до парсинга."""

    async def dispatch(self, request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl is None:
            # Chunked transfer обходит проверку размера — все легитимные
            # клиенты (httpx json=) шлют Content-Length, отклоняем остальных.
            if request.method in ("POST", "PUT", "PATCH"):
                return Response("Content-Length required", status_code=411)
            return await call_next(request)
        try:
            limit = body_limit(request)
            if int(cl) > limit:
                return Response(
                    f"payload too large (> {limit} bytes)",
                    status_code=413,
                )
        except ValueError:
            return Response("invalid Content-Length", status_code=400)
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup / shutdown — DB engine init."""
    from vera_shared.db.engine import close_engine, init_engine
    settings = get_settings()
    await init_engine(settings.database_url)
    log.info("Gateway started, DB connected")

    # Осмысление сессий Claude Code — фоном: в запросе оно не укладывается
    # ни в таймаут nginx, ни в ожидание брокера (см. claude_session_worker).
    from gateway.claude_session_worker import run_forever
    worker = asyncio.create_task(run_forever(), name="claude-session-worker")
    try:
        yield
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await close_engine()


def create_app() -> FastAPI:
    """Factory pattern — для лёгкого тестирования."""
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)

    app = FastAPI(
        title="Vera 3.0 Gateway",
        version="0.3.0",
        lifespan=lifespan,
    )
    app.add_middleware(MaxBodySizeMiddleware)

    app.include_router(nas_queue_router)
    app.include_router(events_router)
    app.include_router(claude_router)
    app.include_router(claude_session_router)
    app.include_router(query_router)
    app.include_router(voice_router)
    app.include_router(voice_command_router)
    app.include_router(voice_command_audio_router)
    app.include_router(locations_router)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "version": "0.3.0"}

    @app.get("/")
    async def root() -> dict:
        return {"service": "vera-gateway", "version": "0.3.0"}

    return app


app = create_app()
