"""Vera 3.0 dashboard — FastAPI app factory + router wiring.

Each page/feature area lives in its own `*_routes.py` module (see
docs/architecture.md for the full list); this file only owns app
bootstrap, favicon serving, and mounting every router.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.room.single_executor import single_executor_mode

from dashboard.approvals_routes import router as approvals_router
from dashboard.assets_routes import router as assets_router
from dashboard.auth_routes import router as auth_router
from dashboard.connection_routes import router as connection_router
from dashboard.console import (
    office_pm,
    office_qa_role,
    office_telemetry,
    pm_server_role,
    prompt_nightly,
)
from dashboard.console.department import roles
from dashboard.console.finance import bybit_worker, fx_worker, mono_sync, poster_sync
from dashboard.console.finance import service as finance_service
from dashboard.console.financier import engine_role as financier_role
from dashboard.console.financier import flag as financier_flag
from dashboard.console.financier import service as financier
from dashboard.console.inbox import finance_worker as finance_inbox
from dashboard.console.inbox import mark_read_permit
from dashboard.console.inbox import worker as inbox_worker
from dashboard.console.legacy_pages import RetiredPages, console_only
from dashboard.console.mount import mount_console
from dashboard.console.pult_bridge import router as pult_bridge_router
from dashboard.console.studio_team import finance_read_stats
from dashboard.console.studio_team.scheduler import start_scheduler, stop_scheduler
from dashboard.entities_routes import router as entities_router
from dashboard.events_routes import router as events_router
from dashboard.gmail_oauth import router as gmail_oauth_router
from dashboard.graph_routes import router as graph_router
from dashboard.home_routes import router as home_router
from dashboard.hub_routes import router as hub_router
from dashboard.instagram_login import router as instagram_login_router
from dashboard.merge_routes import router as merge_router
from dashboard.office_agents_routes import router as office_agents_router
from dashboard.office_files_routes import router as office_files_router
from dashboard.office_guards_routes import router as office_guards_router
from dashboard.office_hourly_routes import router as office_hourly_router
from dashboard.progress_routes import router as progress_router
from dashboard.render import FAVICON_SVG
from dashboard.room_oauth_routes import router as room_oauth_router
from dashboard.search_routes import router as search_router
from dashboard.settings_routes import router as settings_router
from dashboard.slack_connect import router as slack_connect_router
from dashboard.source_actions import router as source_actions_router
from dashboard.sources_routes import router as sources_router
from dashboard.tasks_owner_routes import router as tasks_owner_router
from dashboard.tasks_routes import router as tasks_router
from dashboard.telegram_login import router as telegram_login_router
from dashboard.voice_command_routes import router as voice_command_router
from dashboard.watchdog_loop import start_watchdog, stop_watchdog


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    single_executor_mode()  # неверный ROOM_SINGLE_EXECUTOR валит старт, а не каждый проход сторожа
    await init_engine()
    watchdog = start_watchdog()  # ссылка держится: иначе задачу собирает GC
    review_task = asyncio.create_task(prompt_nightly.loop(), name="prompt-nightly")
    telemetry_task = asyncio.create_task(office_telemetry.office_telemetry_loop(), name="office-telemetry")
    pm_task = asyncio.create_task(office_pm.loop(), name="office-pm")
    inbox_task = asyncio.create_task(inbox_worker.loop(), name="inbox-worker")
    finance_inbox_task = asyncio.create_task(finance_inbox.loop(), name="finance-inbox")
    app.state.bybit_wake = asyncio.Event()
    bybit_task: asyncio.Task[None] | None = None
    bybit_ledger_task: asyncio.Task[None] | None = None
    mono_task: asyncio.Task[None] | None = None
    fx_task: asyncio.Task[None] | None = None
    poster_task: asyncio.Task[None] | None = None
    financier_task: asyncio.Task[None] | None = None
    if finance_service.runs_in_console():  # FINANCE_SYNC=service — циклы в vera3-finance
        bybit_task = asyncio.create_task(bybit_worker.loop(app.state.bybit_wake), name="finance-bybit")
        if bybit_worker.ledger_enabled():
            bybit_ledger_task = asyncio.create_task(bybit_worker.ledger_loop(), name="finance-bybit-ledger")
        mono_task = asyncio.create_task(mono_sync.loop(), name="finance-mono")
        fx_task = asyncio.create_task(fx_worker.loop(), name="finance-fx")
        poster_task = asyncio.create_task(poster_sync.loop(), name="finance-poster")
        if financier_flag.enabled():
            financier_task = asyncio.create_task(financier.loop(), name="financier")
    studio_worker = start_scheduler()  # расписания Студии — только с CONSOLE_STUDIO_SCHEDULER=1
    try:
        yield
    finally:
        await stop_scheduler(telemetry_task)
        await stop_scheduler(review_task)
        await stop_scheduler(financier_task)
        await stop_scheduler(poster_task)
        await stop_scheduler(fx_task)
        await stop_scheduler(mono_task)
        await stop_scheduler(bybit_ledger_task)
        await stop_scheduler(bybit_task)
        await stop_scheduler(finance_inbox_task)
        await stop_scheduler(pm_task)
        await stop_scheduler(inbox_task)
        await stop_scheduler(studio_worker)
        await stop_watchdog(watchdog)
        await finance_read_stats.stop()
        await close_engine()


roles.register(office_qa_role.ROLE)
roles.register(financier_role.ROLE)
roles.register(pm_server_role.ROLE)

app = FastAPI(title="Vera 3.0 Dashboard", lifespan=lifespan)
if console_only():
    app.add_middleware(RetiredPages)

for router in (
    auth_router, home_router, progress_router, events_router,
    sources_router, search_router, settings_router, entities_router,
    graph_router, gmail_oauth_router, instagram_login_router,
    telegram_login_router, slack_connect_router, source_actions_router,
    assets_router, connection_router, merge_router,
    room_oauth_router, tasks_router, tasks_owner_router, office_hourly_router,
    approvals_router, hub_router, office_files_router, office_guards_router,
    office_agents_router, voice_command_router,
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
