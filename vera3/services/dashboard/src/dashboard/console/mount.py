"""Подключение пульта к приложению дашборда."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dashboard.console import actions, auth_routes, cf_routes, routes
from dashboard.console.headers import PrivateNoStore
from dashboard.console.pages import STATIC_DIR


def mount_console(app: FastAPI) -> None:
    app.add_middleware(PrivateNoStore)
    for router in (auth_routes.router, routes.router, routes.api, actions.router,
                   cf_routes.router):
        app.include_router(router)
    app.mount("/console/static", StaticFiles(directory=STATIC_DIR), name="console-static")
