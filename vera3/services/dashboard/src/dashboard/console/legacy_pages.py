"""Перенаправление закладок на удалённые страницы Веры и старого Офиса (часть R3).

Страницы, у которых есть замена в пульте, удалены из кода. Любая старая закладка
(GET) уходит на новое место в пульте: 303 на `CONSOLE_BASE_URL/#раздел`. Остаются
на месте и сюда не попадают: журнал правок `/journal` (его экрана в пульте пока нет, до переноса он отдаёт прежнюю страницу), вход и SSO, OAuth, MCP, вебхуки, отчёты и файлы
Офиса, голосовые просьбы, формы подключения источников (в том числе вход по коду
Telegram и Instagram, он ждёт часть L1), POST и JSON-ручки. Фильтры и параметры
запроса на новый адрес не переносятся.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# Точные пути. Ключи разделов: `console/static/js/apps.js`.
SECTIONS = {
    "/": "summary",
    "/tasks": "tasks",
    "/events": "vera-events",
    "/sources": "connectors",
    "/settings": "processing",
    "/approvals": "vera-approvals",
    "/hub": "hub",
    "/graph": "vera-people",
    "/entities/duplicates": "vera-dupes",
    "/search-ui": "vera-search",
    "/_progress": "vera-progress",
    "/office/hourly": "summary",
    "/office/hourly/mobile": "summary",  # виджет Android удалён
}


def _destination(path: str) -> str | None:
    if path in SECTIONS:
        return SECTIONS[path]
    if re.fullmatch(r"/sources/[^/]+(?:/panel)?", path):
        return "connectors"
    if event := re.fullmatch(r"/events/([^/]+)", path):
        ident = event[1]
        if re.fullmatch(r"[1-9][0-9]{0,18}", ident) and int(ident) < 2**63:
            return f"event:{ident}"
        return "vera-events"
    if re.fullmatch(r"/ui/chat/[^/]+", path):
        return "summary"
    for pattern in (r"/tasks/([^/]+)/([^/]+)", r"/office/hourly/(?:detail|mobile)/([^/]+)/([^/]+)"):
        if task := re.fullmatch(pattern, path):
            room, ident = task.groups()
            encoded = quote(ident, safe="")
            if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", room) and len(encoded) <= 512:
                return f"task:{room}:{encoded}"
            return "tasks"
    return None


class RetiredPages:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "GET":
            dest = _destination(scope["path"])
            if dest:
                from dashboard.console.session import console_base_url

                redirect = RedirectResponse(f"{console_base_url()}/#{dest}", status_code=303,
                                            headers={"Cache-Control": "private, no-store",
                                                     "Referrer-Policy": "no-referrer"})
                await redirect(scope, receive, send)
                return
        await self.app(scope, receive, send)
