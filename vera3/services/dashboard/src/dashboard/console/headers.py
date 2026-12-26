"""Заголовки защиты и кэша на всех ответах приложения: одна middleware `SecurityHeaders`, подключает `app.py`.

Пульт (`/console…`): CSP `pages.SECURITY_HEADERS`; `no-store` и `no-referrer` на всё приватное; статика этой сборки —
навсегда, остальная с перепроверкой. Файлы библиотеки (`library.py`) сами задают срок хранения, отказы по ним не кэшируются.

Старые страницы (вход, подключение источников, страницы Офиса) — правило `legacy_headers`: в них встроенные `<script>`
и `style=`, виджет telegram.org, а формы после отправки уходят редиректом в Пульт. Личное не кэшируется (`no-store`),
кроме общей статики `/ui/` и значка. `Referrer-Policy: same-origin`, а не `no-referrer`: иначе браузер шлёт формы
с `Origin: null` (см. `room_oauth_routes`). Заголовки, которые маршрут поставил сам (виджет входа, письмо в песочнице,
согласие OAuth), не перезаписываются.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dashboard.console.pages import SECURITY_HEADERS, STATIC_VERSION

_PRIVATE = ("/console", "/api/tg_login")
_PUBLIC = "/console/static/"
_CURRENT = f"{_PUBLIC}{STATIC_VERSION}/"
_FOREVER = "public, max-age=31536000, immutable"
_LIBRARY = "/console/library/"
# Статика старых страниц без данных: срок хранения задаёт сам маршрут (`assets_routes`, значок в `app.py`).
_SHARED = ("/ui/", "/favicon.")
_NETLOC = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")


def is_private(path: str) -> bool:
    """Пульт и возврат виджета входа: `no-store` и `no-referrer` поверх того, что поставил маршрут."""
    return path.startswith(_PRIVATE) and not path.startswith(_PUBLIC)


def is_console(path: str) -> bool:
    """Ответ Пульта: строгая CSP. Всё остальное приложение — старые страницы."""
    return path.startswith("/console")


def _origin(url: str) -> str:
    """`схема://хост[:порт]` из адреса настройки (http — только стенд тестов); уходит в заголовок, без `;` и пробелов."""
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not _NETLOC.fullmatch(parts.netloc):
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def legacy_headers() -> dict[str, str]:
    """CSP старых страниц. Формы ведут только сюда и в Пульт: выход и отключение источника кончаются его адресом."""
    from dashboard.console.session import console_base_url, dashboard_base_url

    origins = (_origin(dashboard_base_url()), _origin(console_base_url()))
    targets = " ".join(dict.fromkeys(("'self'", *(o for o in origins if o))))
    return {
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: https://telegram.org; "
            "frame-src https://oauth.telegram.org; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
            f"form-action {targets}"),
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    }


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self._app(scope, receive, send)
        path = scope["path"]
        policy = SECURITY_HEADERS if is_console(path) else legacy_headers()
        no_store = False
        if path.startswith(_PUBLIC):
            forced = {"Cache-Control": "no-cache"}
        elif is_private(path):
            forced = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        else:
            forced, no_store = {}, not path.startswith(_SHARED)

        async def stamped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                kept = headers.get("Cache-Control") if path.startswith(_LIBRARY) else None
                headers.update(forced)
                # Адрес другой сборки отдаёт нынешний файл, поэтому навсегда его запоминать нельзя, как и отказ.
                if path.startswith(_CURRENT) and message["status"] in (200, 206, 304):
                    kept = _FOREVER
                if kept:
                    headers["Cache-Control"] = kept
                # «private, no-store» маршрута остаётся как есть, любое другое значение — личное, не хранить
                if no_store and "no-store" not in headers.get("Cache-Control", ""):
                    headers["Cache-Control"] = "no-store"
                for name, value in policy.items():
                    headers.setdefault(name, value)
            await send(message)

        return await self._app(scope, receive, stamped)
