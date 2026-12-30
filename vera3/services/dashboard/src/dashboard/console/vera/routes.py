"""Сборка маршрутов раздела «Вера»: один список для подключения к приложению пульта."""
from __future__ import annotations

from fastapi import APIRouter

from dashboard.console import threads_routes
from dashboard.console.vera import (
    approvals,
    connect,
    deploy_params,
    duplicates,
    events,
    hub_access,
    hub_admin,
    hub_login,
    people,
    people_edit,
    progress,
    search,
    wiki,
    wiki_attachments,
)

ROUTERS: tuple[APIRouter, ...] = (
    threads_routes.router,
    search.router, events.router, people.router, people_edit.router, duplicates.router,
    approvals.router, progress.router, hub_admin.router, hub_access.router, hub_login.router,
    connect.router, deploy_params.router, wiki.router,
    wiki_attachments.router,
)
