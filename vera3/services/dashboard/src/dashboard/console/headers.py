"""`no-store` и `no-referrer` на всё приватное: вход, страницы и API пульта, включая отказы."""
from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_PRIVATE = ("/console", "/api/tg_login")
_PUBLIC = "/console/static/"


def is_private(path: str) -> bool:
    return path.startswith(_PRIVATE) and not path.startswith(_PUBLIC)


class PrivateNoStore:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_private(scope["path"]):
            return await self._app(scope, receive, send)

        async def stamped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        return await self._app(scope, receive, stamped)
