"""Подключение пульта к приложению дашборда."""
from __future__ import annotations

import os
import re

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from dashboard.console import (
    actions,
    auth_routes,
    automation,
    broker_management,
    broker_models,
    broker_observability,
    broker_projects,
    broker_queues,
    broker_resources,
    cf_routes,
    cloud_launchers_routes,
    connectors,
    direct_login,
    duet_wake_routes,
    family_api,
    family_public,
    hub_api,
    instagram,
    library,
    listener_devices,
    machine_leads_api,
    office_journal,
    office_telemetry,
    pages,
    personal_keepers_api,
    prefs,
    routes,
    session_release,
    sniffer,
    sniffer_connectors,
    studio,
    studio_tasks,
    threads_routes,
    whatsapp,
)
from dashboard.console.department import api as department
from dashboard.console.department import documents
from dashboard.console.finance import api as finance
from dashboard.console.inbox import api as inbox
from dashboard.console.pages import STATIC_DIR
from dashboard.console.studio_team import api as studio_team
from dashboard.console.vera.routes import ROUTERS as vera_routers

# Вкладки, открытые до переезда static/studio, подгружают модули по старым адресам.
moved = APIRouter()
_SHARED = {"ui.js": "js/kit.js", "dusk.webp": "img/dusk.webp", "mark.svg": "img/mark.svg"}


@moved.get("/console/static/studio/{name}", include_in_schema=False)
def moved_studio_file(name: str) -> RedirectResponse:
    """Старый адрес `static/studio/<файл>` ведёт на новое место файла."""
    if "/" in name or "\\" in name or name.startswith("."):
        return RedirectResponse("/console/static/", status_code=308)
    target = _SHARED.get(name) or ("css/" + name if name.endswith(".css") else "js/views/" + name)
    return RedirectResponse("/console/static/" + target, status_code=308)


class BuildStatic(StaticFiles):
    """`/console/static/<сборка>/<файл>` и прежний адрес без сборки ведут на один файл.

    Код и стили чужой сборки не отдаются: вкладка, открытая до выкладки, иначе молча смешала бы новый раздел
    с прежними модулями. Получив 404, раздел предлагает обновить страницу (`apps.js`). Картинки отдаются любые."""

    def get_path(self, scope: Scope) -> str:
        path = super().get_path(scope)
        build, _, rest = path.partition(os.sep)
        if not rest or not re.fullmatch("[0-9a-f]{12}", build):
            return path
        if build != pages.STATIC_VERSION and rest.endswith((".js", ".css")):
            raise HTTPException(404)
        return rest

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path.replace(os.sep, "/") == pages.START_CSS:
            return Response(pages.start_styles(), media_type="text/css")
        return await super().get_response(path, scope)


def mount_console(app: FastAPI) -> None:
    """Маршруты Пульта. Заголовки защиты ставит `headers.SecurityHeaders`, её подключает `app.py` на всё приложение."""
    app.include_router(moved)
    for router in (auth_routes.router, direct_login.router, routes.router, routes.api, actions.router,
                   cf_routes.router, duet_wake_routes.router, cloud_launchers_routes.router, studio.api, studio_team.router, studio_tasks.router, broker_management.router, broker_queues.router,
                   broker_models.router,
                   broker_observability.router, broker_projects.router, broker_resources.router,
                   # Match the specific Instagram path before /connectors/{key}/disconnect.
                   instagram.router,
                   department.router, documents.router, automation.router, inbox.router, connectors.router, office_journal.router, office_telemetry.router,
                   session_release.router, machine_leads_api.router, personal_keepers_api.router, listener_devices.owner, listener_devices.signals, whatsapp.router, finance.router,
                   prefs.router, family_api.router, family_public.router, hub_api.router, sniffer.router, sniffer_connectors.router,
                   library.router, threads_routes.callbacks, *vera_routers):
        app.include_router(router)
    app.mount("/console/static", BuildStatic(directory=STATIC_DIR), name="console-static")
