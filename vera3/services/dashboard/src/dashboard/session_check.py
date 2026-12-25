"""Сверка cookie дашборда с закрытыми входами до обработки запроса. Дальше `auth` отвечает из памяти."""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from dashboard import closed_sessions
from dashboard.auth import COOKIE_NAME, session_claims
from dashboard.render import _NOTICE

PAGE = _NOTICE.replace("__TITLE__", "Проверка входа недоступна").replace("__MSG__", "Обновите страницу через минуту.")


class SessionCheck:
    """У `/console/` своя cookie и своя проверка. Без подписанной cookie запросов к базе нет."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith("/console/") and scope["path"] != "/api/logout":
            claims = session_claims(Request(scope).cookies.get(COOKIE_NAME))
            if claims is not None:
                try:
                    await closed_sessions.refresh(*claims)
                except closed_sessions.SessionCheckUnavailable:
                    page = HTMLResponse(PAGE, status_code=503, headers={"Cache-Control": "no-store"})
                    await page(scope, receive, send)
                    return
        await self.app(scope, receive, send)
