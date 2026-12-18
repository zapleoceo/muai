"""Подключение пульта к приложению дашборда."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dashboard.console import (
    actions,
    auth_routes,
    broker_keys,
    broker_management,
    broker_ops,
    broker_projects,
    broker_runs,
    cf_routes,
    connectors,
    listener_devices,
    routes,
    studio,
    studio_tasks,
    whatsapp,
)
from dashboard.console.department import api as department
from dashboard.console.department import documents
from dashboard.console.finance import api as finance
from dashboard.console.headers import PrivateNoStore
from dashboard.console.inbox import api as inbox
from dashboard.console.pages import STATIC_DIR
from dashboard.console.studio_team import api as studio_team


def mount_console(app: FastAPI) -> None:
    app.add_middleware(PrivateNoStore)
    for router in (auth_routes.router, routes.router, routes.api, actions.router,
                   cf_routes.router, studio.api, studio_team.router, studio_tasks.router, broker_management.router,
                   broker_keys.router, broker_projects.router, broker_runs.router,
                   broker_ops.router,
                   department.router, documents.router, inbox.router, connectors.router,
                   listener_devices.owner, listener_devices.signals, whatsapp.router, finance.router):
        app.include_router(router)
    app.mount("/console/static", StaticFiles(directory=STATIC_DIR), name="console-static")
