"""Вход в пульт виджетом Telegram прямо на my.zapleo.com (без захода на dima.veranda.my).

Включается `CONSOLE_LOGIN_HOSTS` (список хостов через запятую): пока пусто, пульт входит
через дашборд (`console_sso`). Включать только после `/setdomain` в BotFather на тот же хост:
виджет принимает один домен на бота. Порядок переключения — docs/office-panel.md.
"""
from __future__ import annotations

import os
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from dashboard.auth import OWNER_ID, get_bot_username, verify_telegram_auth
from dashboard.console import session

router = APIRouter()

WIDGET_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self' https://telegram.org; "
                                "frame-src https://oauth.telegram.org; "
                                "img-src 'self' data: https://telegram.org; "
                                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
}


def login_hosts() -> frozenset[str]:
    raw = os.environ.get("CONSOLE_LOGIN_HOSTS", "")
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def is_direct_host(request: Request) -> bool:
    """Хост запроса (без порта) входит в `CONSOLE_LOGIN_HOSTS`; пустой список — выключено."""
    host = request.headers.get("host", "").lower().rsplit(":", 1)[0]
    return host in login_hosts()


def widget_page() -> HTMLResponse:
    bot = escape(get_bot_username(), quote=True)
    auth_url = escape(f"{session.console_base_url()}/auth/tg", quote=True)
    body = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Vera OS — вход</title>'
        '<link rel="icon" href="static/studio/mark.svg">'
        '<link rel="stylesheet" href="static/studio/desk.css"></head>'
        '<body class="signin"><main><img width="88" height="88" src="static/studio/mark.svg" alt="">'
        '<h1>Vera OS</h1><p>Вход для владельца через Telegram</p>'
        '<div style="display:flex;justify-content:center;margin-top:30px">'
        '<script async src="https://telegram.org/js/telegram-widget.js?22" '
        f'data-telegram-login="{bot}" data-size="large" data-radius="10" '
        f'data-auth-url="{auth_url}" data-request-access="write"></script>'
        '</div></main></body></html>')
    return HTMLResponse(body, headers=WIDGET_HEADERS)


@router.get("/console/auth/tg", response_model=None)
async def console_tg_login(request: Request) -> Response:
    """Возврат виджета: подпись Telegram и владелец → сессия пульта, host-only cookie."""
    if not is_direct_host(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    user_id = verify_telegram_auth(dict(request.query_params))
    if user_id is None or user_id != OWNER_ID:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    resp = RedirectResponse("/", status_code=303)
    session.set_session(resp)
    return resp
