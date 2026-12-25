"""`no-store` и `no-referrer` на всё приватное; статика этой сборки — навсегда, остальная с перепроверкой.
Файлы библиотеки (`library.py`) сами задают срок хранения, отказы по ним не кэшируются."""
from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dashboard.console.pages import STATIC_VERSION

_PRIVATE = ("/console", "/api/tg_login")
_PUBLIC = "/console/static/"
_CURRENT = f"{_PUBLIC}{STATIC_VERSION}/"
_FOREVER = "public, max-age=31536000, immutable"
_LIBRARY = "/console/library/"


def is_private(path: str) -> bool:
    return path.startswith(_PRIVATE) and not path.startswith(_PUBLIC)


class PrivateNoStore:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(_PUBLIC):
            headers_to_set = {"Cache-Control": "no-cache"}
        elif scope["type"] == "http" and is_private(scope["path"]):
            headers_to_set = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        else:
            return await self._app(scope, receive, send)

        async def stamped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                kept = headers.get("Cache-Control") if scope["path"].startswith(_LIBRARY) else None
                headers.update(headers_to_set)
                # Адрес другой сборки отдаёт нынешний файл, поэтому навсегда его запоминать нельзя, как и отказ.
                if scope["path"].startswith(_CURRENT) and message["status"] in (200, 206, 304):
                    kept = _FOREVER
                if kept:
                    headers["Cache-Control"] = kept
            await send(message)

        return await self._app(scope, receive, stamped)
