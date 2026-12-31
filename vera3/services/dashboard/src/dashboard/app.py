"""Vera 3.0 dashboard — FastAPI app factory + router wiring.

Each page/feature area lives in its own `*_routes.py` module (see
docs/architecture.md for the full list); this file only owns app
bootstrap, favicon serving, and mounting every router.
"""
from __future__ import annotations

import asyncio
import gc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from vera_shared.db.engine import close_engine, init_engine

from dashboard import background
from dashboard.access_log import hide_login_codes
from dashboard.assets_routes import router as assets_router
from dashboard.auth_routes import router as auth_router
from dashboard.console import assignments, broker_api
from dashboard.console.headers import SecurityHeaders
from dashboard.console.inbox import mark_read_permit
from dashboard.console.legacy_pages import RetiredPages
from dashboard.console.mount import mount_console
from dashboard.console.pult_bridge import router as pult_bridge_router
from dashboard.console.studio_team import finance_read_stats
from dashboard.entities_routes import router as entities_router
from dashboard.gmail_oauth import router as gmail_oauth_router
from dashboard.loops_owner import Owner
from dashboard.office_agents_routes import router as office_agents_router
from dashboard.office_files_routes import router as office_files_router
from dashboard.office_guards_routes import router as office_guards_router
from dashboard.office_hourly_routes import router as office_hourly_router
from dashboard.render import FAVICON_SVG
from dashboard.room_oauth_routes import router as room_oauth_router
from dashboard.session_check import SessionCheck
from dashboard.slack_connect import router as slack_connect_router
from dashboard.source_actions import router as source_actions_router
from dashboard.stepan_demo import router as stepan_demo_router
from dashboard.tasks_owner_routes import router as tasks_owner_router
from dashboard.telegram_login import router as telegram_login_router
from dashboard.voice_command_routes import router as voice_command_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await init_engine()
    app.state.bybit_wake = asyncio.Event()
    # PULT_LOOPS=service — циклы ведёт vera3-pult-worker
    loops = Owner(lambda: background.specs(app.state.bybit_wake)) if background.runs_in_console() else None
    recovery = asyncio.create_task(assignments.recovery_loop(), name="assignment-recovery")
    # Загруженный код и модели живут до остановки. Без этого полная сборка мусора обходит их при каждом
    # десятке чтений и держит поток сотни миллисекунд.
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)
        await assignments.stop()
        if loops:
            await loops.stop()
        await finance_read_stats.stop()
        await broker_api.close()
        await close_engine()


hide_login_codes()
# описание API не публикуем: app.openapi() в коде работает, адреса /docs, /redoc, /openapi.json — 404
app = FastAPI(title="Vera 3.0 Dashboard", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionCheck)
app.add_middleware(RetiredPages)
# последней — снаружи: заголовки защиты получают и ответы двух слоёв выше, и все страницы приложения
app.add_middleware(SecurityHeaders)

for router in (
    auth_router, assets_router, entities_router, gmail_oauth_router,
    telegram_login_router, slack_connect_router, source_actions_router,
    room_oauth_router, tasks_owner_router, office_hourly_router, office_files_router,
    office_guards_router, office_agents_router, voice_command_router, stepan_demo_router,
):
    app.include_router(router)

mount_console(app)
app.include_router(pult_bridge_router)
app.include_router(mark_read_permit.router)


@app.get("/favicon.svg")
async def favicon_svg() -> Response:
    return Response(content=FAVICON_SVG, media_type="image/svg+xml",
                     headers={"Cache-Control": "public, max-age=86400"})


@app.get("/favicon.ico")
async def favicon_ico() -> Response:
    # Modern browsers (2020+) accept image/svg+xml at .ico paths — avoids
    # 404 spam in dev consoles without shipping a separate bitmap.
    return Response(content=FAVICON_SVG, media_type="image/svg+xml",
                     headers={"Cache-Control": "public, max-age=86400"})
