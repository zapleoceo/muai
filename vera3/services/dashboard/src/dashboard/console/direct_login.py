"""Вход в пульт виджетом Telegram прямо на my.zapleo.com (без захода на dima.veranda.my).

Включается `CONSOLE_LOGIN_HOSTS` (список хостов через запятую): пока пусто, пульт входит
через дашборд (`console_sso`). Включать только после `/setdomain` в BotFather на тот же хост:
виджет принимает один домен на бота. Порядок переключения — docs/office-panel.md.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import time
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from dashboard.auth import (
    OWNER_ID,
    get_bot_username,
    read_signed,
    sign,
    verify_telegram_auth,
)
from dashboard.console import session, sso_repo

router = APIRouter()
log = logging.getLogger(__name__)
TG_NONCE_COOKIE = "vera3_console_tg"
DASHBOARD_CODE_TTL_S = 60
# куда мост может вести на дашборде: страницы подключения источников и главная
_NEXT = re.compile(r"/(?:sources/[a-z0-9_-]{1,40}/connect|sources/telegram/connect/(?:primary|new|[a-f0-9]{16})"
                   r"|sources/gmail/connect/[1-9][0-9]{0,8})?")

WIDGET_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self' https://telegram.org; "
                                "frame-src https://oauth.telegram.org; style-src 'self' 'unsafe-inline'; "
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
    """Страница виджета; попытка входа привязана к браузеру: nonce в cookie, его хеш в `state`."""
    nonce = secrets.token_urlsafe(24)
    bot = escape(get_bot_username(), quote=True)
    auth_url = escape(f"{session.console_base_url()}/auth/tg?state={session.state_of(nonce)}", quote=True)
    body = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="theme-color" content="#001a44">'
        '<title>Vera OS — вход</title>'
        '<link rel="icon" href="static/img/mark.svg">'
        '<link rel="stylesheet" href="static/css/desk.css">'
        '<link rel="stylesheet" href="static/css/glass.css"></head>'
        '<body class="signin dark"><script src="static/js/appearance.js"></script>'
        '<main><img width="88" height="88" src="static/img/mark.svg" alt="">'
        '<h1>Vera OS</h1><p>Вход для владельца через Telegram</p>'
        '<div>'
        '<script async src="https://telegram.org/js/telegram-widget.js?22" '
        f'data-telegram-login="{bot}" data-size="large" data-radius="10" '
        f'data-auth-url="{auth_url}"></script>'
        '</div></main></body></html>')
    resp = HTMLResponse(body, headers=WIDGET_HEADERS)
    resp.set_cookie(TG_NONCE_COOKIE, nonce, max_age=session.NONCE_TTL_S, httponly=True,
                    secure=True, samesite="lax", path="/")
    return resp


async def _login_refusal(request: Request) -> tuple[str, int] | None:
    """Почему вход не принят (текст и код ответа) или None; принятая подпись гасится."""
    fields = dict(request.query_params)
    state = fields.pop("state", "")
    nonce = request.cookies.get(TG_NONCE_COOKIE)
    if not nonce or not session.is_state(state) or not secrets.compare_digest(
            session.state_of(nonce), state):
        return "login attempt not started in this browser", 403
    user_id = verify_telegram_auth(fields)
    if user_id is None or user_id != OWNER_ID:
        return "forbidden", 403
    try:
        first = await sso_repo.redeem_signature(fields["hash"])
    except (SQLAlchemyError, OSError):
        log.exception("telegram login redemption failed")
        return "login unavailable", 503
    return None if first else ("login already used", 403)


async def _signed_in(request: Request) -> bool:
    return await session.active_session(request.cookies.get(session.CONSOLE_COOKIE)) is not None


@router.get("/console/auth/tg", response_model=None)
async def console_tg_login(request: Request) -> Response:
    """Возврат виджета: подпись Telegram и владелец → сессия пульта, host-only cookie."""
    if not is_direct_host(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if (refusal := await _login_refusal(request)) is not None:
        message, status = refusal
        # обновление страницы после входа: работает уже выданная сессия, новая не выдаётся
        try:
            if await _signed_in(request):
                return RedirectResponse("/", status_code=303)
        except session.SessionCheckUnavailable:
            message, status = "login check unavailable", 503
        return JSONResponse({"error": message}, status_code=status)
    resp = RedirectResponse("/", status_code=303)
    session.set_session(resp)
    resp.delete_cookie(TG_NONCE_COOKIE, path="/")
    return resp


@router.get("/console/dashboard-login", response_model=None)
async def console_dashboard_login(request: Request, next: str = "/") -> Response:
    """Мост в дашборд: сессия пульта выдаёт код на минуту, дашборд ставит свою cookie.

    Нужен, когда виджет живёт только на my.zapleo.com: страницам `/sources/.../connect` и
    OAuth на dima.veranda.my тоже нужна сессия дашборда."""
    try:
        signed_in = await _signed_in(request)
    except session.SessionCheckUnavailable:
        return JSONResponse({"error": "login check unavailable"}, status_code=503)
    if not signed_in:
        return RedirectResponse("/", status_code=303)
    target = next if _NEXT.fullmatch(next) else "/"
    code = sign(f"dash:{OWNER_ID}:{int(time.time())}")
    return RedirectResponse(f"{session.dashboard_base_url()}/dashboard-sso?code={code}&next={target}",
                            status_code=303)


def dashboard_login_url(next_path: str) -> str:
    return f"{session.console_base_url()}/dashboard-login?next={next_path}"


def dashboard_code_ok(code: str) -> bool:
    parts = (read_signed(code) or "").split(":")
    if len(parts) != 3 or parts[0] != "dash" or parts[1] != str(OWNER_ID) or not parts[2].isdigit():
        return False
    return -session.CLOCK_SKEW_S <= time.time() - int(parts[2]) <= DASHBOARD_CODE_TTL_S


def safe_next(value: str) -> str:
    return value if _NEXT.fullmatch(value) else "/"
