"""Закладки на удалённые страницы Веры и старого Офиса: GET уходит в раздел пульта (303).

Вход и SSO, OAuth, MCP, отчёты и файлы Офиса, `/office/hourly`, голосовые просьбы, формы
подключения источников, POST и JSON-ручки сюда не попадают. Параметры запроса не переносятся.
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
    "/people": "agents-live",
    "/search-ui": "vera-search",
    "/_progress": "vera-progress",
    "/office/hourly/mobile": "summary",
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
    for pattern in (r"/tasks/([^/]+)/([^/]+)", r"/office/hourly/mobile/([^/]+)/([^/]+)"):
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

                base = console_base_url()
                # пульт на этом же адресе: его «/» — сама закладка, без /console вышла бы петля
                if base.partition("://")[2].encode() == dict(scope["headers"]).get(b"host"):
                    base += "/console"
                redirect = RedirectResponse(f"{base}/#{dest}", status_code=303,
                                            headers={"Cache-Control": "private, no-store",
                                                     "Referrer-Policy": "no-referrer"})
                await redirect(scope, receive, send)
                return
        await self.app(scope, receive, send)
