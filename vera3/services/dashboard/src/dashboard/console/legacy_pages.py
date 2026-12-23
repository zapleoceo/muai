"""Retire a closed set of dashboard pages, never a host or an API prefix."""
from __future__ import annotations

import os
import re
from urllib.parse import quote

from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# Keep login, SSO, OAuth, reports, uploads, voice receipts and connector forms
# on the original origin. No POST, JSON, static file or media route is moved.
_SECTIONS = {
    "/": "summary", "/tasks": "tasks", "/events": "inbox", "/sources": "connectors",
    "/settings": "processing", "/approvals": "approvals", "/hub": "hub",
    "/graph": "summary", "/entities/duplicates": "summary", "/people": "agents-live",
}


def console_only() -> bool:
    return os.environ.get("CONSOLE_ONLY_HTML") == "1"


def _destination(path: str) -> str | None:
    if path in _SECTIONS:
        return _SECTIONS[path]
    if re.fullmatch(r"/sources/[^/]+(?:/panel)?", path):
        return "connectors"
    if event := re.fullmatch(r"/events/([^/]+)", path):
        ident = event[1]
        if re.fullmatch(r"[1-9][0-9]{0,18}", ident) and int(ident) < 2**63:
            return f"event:{ident}"
        return "inbox"
    if task := re.fullmatch(r"/tasks/([^/]+)/([^/]+)", path):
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
