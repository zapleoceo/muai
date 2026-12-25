"""Login/logout routes — pairs with the auth/session logic in `auth.py`."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from dashboard.auth import (
    COOKIE_NAME,
    LOGIN_UNAVAILABLE,
    LOGIN_USED,
    OWNER_ID,
    get_bot_username,
    is_owner_session,
    issue_session,
    verify_telegram_auth,
)
from dashboard.console import direct_login, sso_repo
from dashboard.console.session import SSO_STATE_COOKIE, is_state
from dashboard.csrf import same_origin_or_403
from dashboard.render import (
    _AUTH_ERROR,
    _LOGIN_HTML,
    _LOGIN_REFUSED,
    FAVICON_LINKS,
)

router = APIRouter()
log = logging.getLogger(__name__)


def _set_session_cookie(resp: Response) -> None:
    cookie, ttl = issue_session()
    resp.set_cookie(
        COOKIE_NAME, cookie,
        max_age=ttl, httponly=True, secure=True, samesite="lax", path="/",
    )


def _after_login(request: Request) -> str:
    """Возврат в пульт после входа: из cookie берётся только hex-state, не адрес."""
    state = request.cookies.get(SSO_STATE_COOKIE, "")
    return f"/console-sso?state={state}" if is_state(state) else "/"


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if direct_login.login_hosts():
        # виджет теперь на домене пульта: сессию дашборда выдаёт мост из пульта
        return RedirectResponse(direct_login.dashboard_login_url("/"), status_code=303)
    bot = get_bot_username()
    return HTMLResponse(
        _LOGIN_HTML.replace("__BOT__", bot).replace("__FAVICON__", FAVICON_LINKS)
    )


def _login_error(message: str) -> str:
    page = _LOGIN_REFUSED if message in (LOGIN_USED, LOGIN_UNAVAILABLE) else _AUTH_ERROR
    return page.replace("__MSG__", message)


async def _code_refusal(code: str) -> tuple[str, int] | None:
    """Почему код моста не принят (текст и код ответа) или None; принятый код гасится."""
    if not direct_login.dashboard_code_ok(code):
        return "Код входа не принят", 403
    try:
        return None if await sso_repo.redeem(code) else (LOGIN_USED, 403)
    except (SQLAlchemyError, OSError):
        log.exception("dashboard code redemption failed")
        return LOGIN_UNAVAILABLE, 503


@router.get("/dashboard-sso", response_model=None)
async def dashboard_sso(request: Request, code: str, next: str = "/"):
    """Приём кода моста из пульта: один раз, минута; открывает сессию дашборда."""
    private = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    refusal = await _code_refusal(code)
    if refusal and not is_owner_session(request.cookies.get(COOKIE_NAME)):
        message, status = refusal
        return HTMLResponse(_login_error(message), status_code=status, headers=private)
    resp = RedirectResponse(direct_login.safe_next(next), status_code=303, headers=private)
    if refusal is None:
        _set_session_cookie(resp)
    return resp


async def _login_refusal(data: dict[str, str]) -> tuple[str, int] | None:
    """Почему вход не принят (текст и код ответа) или None; принятая подпись гасится."""
    user_id = verify_telegram_auth(data)
    if user_id is None:
        return "Невалидная подпись Telegram", 403
    if user_id != OWNER_ID:
        return f"Доступ запрещён для user_id {user_id}", 403
    try:
        first = await sso_repo.redeem_signature(data["hash"])
    except (SQLAlchemyError, OSError):
        log.exception("telegram login redemption failed")
        return LOGIN_UNAVAILABLE, 503
    return None if first else (LOGIN_USED, 403)


@router.get("/api/tg_login")
async def tg_login(request: Request):
    refusal = await _login_refusal(dict(request.query_params))
    # обновление страницы после входа: работает уже выданная сессия, новая не выдаётся
    if refusal and not is_owner_session(request.cookies.get(COOKIE_NAME)):
        message, status = refusal
        return HTMLResponse(
            _login_error(message), status_code=status,
        )
    resp = RedirectResponse(url=_after_login(request), status_code=303)
    if refusal is None:
        _set_session_cookie(resp)
    return resp


@router.post("/api/logout", response_model=None)
async def logout(request: Request):
    """Только POST со страницы дашборда: GET-выход позволял чужому сайту разлогинить владельца
    картинкой или ссылкой."""
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@router.get("/api/logout")
async def logout_link() -> RedirectResponse:
    """Старые закладки на GET-выход: сессию не трогаем, ведём на главную."""
    return RedirectResponse(url="/", status_code=303)


@router.get("/healthz")
async def healthz():
    return {"ok": True, "service": "dashboard"}
