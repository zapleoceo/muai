"""Сборка маршрутов раздела «Вера»: один список для подключения к приложению пульта."""
from __future__ import annotations

from fastapi import APIRouter

from dashboard.console.vera import (
    approvals,
    connect,
    duplicates,
    events,
    hub_admin,
    journal,
    people,
    people_edit,
    progress,
    search,
)

ROUTERS: tuple[APIRouter, ...] = (
    search.router, events.router, people.router, people_edit.router, duplicates.router,
    approvals.router, progress.router, journal.router, hub_admin.router, connect.router,
)
