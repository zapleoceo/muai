"""Login/logout routes — pairs with the auth/session logic in `auth.py`."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from dashboard import closed_sessions
from dashboard.auth import (
    COOKIE_NAME,
    LOGIN_STALE,
    LOGIN_UNAVAILABLE,
    LOGIN_USED,
    LOGOUT_ALL_FAILED,
    LOGOUT_NOT_SAVED,
    OWNER_ID,
    close_session,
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
    _LOGOUT_ALL,
    _NOTICE,
    FAVICON_LINKS,
    owner_or_redirect,
)

router = APIRouter()
log = logging.getLogger(__name__)


def _set_session_cookie(resp: Response, login_at: int | None = None) -> None:
    cookie, ttl = issue_session(login_at)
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
    page = _LOGIN_REFUSED if message in (LOGIN_STALE, LOGIN_USED, LOGIN_UNAVAILABLE) else _AUTH_ERROR
    return page.replace("__MSG__", message)


async def _login_by_code(code: str) -> int | tuple[str, int]:
    """Секунда нового входа или отказ (текст и код ответа); принятый код моста гасится."""
    login = direct_login.dashboard_code_login(code)
    if login is None:
        return "Код входа не принят", 403
    try:
        if not await sso_repo.redeem(code):
            return LOGIN_USED, 403
        return await closed_sessions.admit(*login) or ("Код входа не принят", 403)
    except (SQLAlchemyError, OSError, closed_sessions.SessionCheckUnavailable):
        log.exception("dashboard code redemption failed")
        return LOGIN_UNAVAILABLE, 503


@router.get("/dashboard-sso", response_model=None)
async def dashboard_sso(request: Request, code: str, next: str = "/"):
    """Приём кода моста из пульта: один раз, минута; открывает сессию дашборда."""
    private = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    login = await _login_by_code(code)
    if not isinstance(login, int) and not is_owner_session(request.cookies.get(COOKIE_NAME)):
        message, status = login
        return HTMLResponse(_login_error(message), status_code=status, headers=private)
    resp = RedirectResponse(direct_login.safe_next(next), status_code=303, headers=private)
    if isinstance(login, int):
        _set_session_cookie(resp, login)
    return resp


async def _login_by_telegram(data: dict[str, str]) -> int | tuple[str, int]:
    """Секунда нового входа или отказ (текст и код ответа); принятая подпись гасится."""
    user_id = verify_telegram_auth(data)
    if user_id is None:
        return LOGIN_STALE, 403
    if user_id != OWNER_ID:
        return f"Доступ запрещён для user_id {user_id}", 403
    try:
        if not await sso_repo.redeem_signature(data["hash"]):
            return LOGIN_USED, 403
        return await closed_sessions.admit("", int(data["auth_date"])) or (LOGIN_STALE, 403)
    except (SQLAlchemyError, OSError, closed_sessions.SessionCheckUnavailable):
        log.exception("telegram login redemption failed")
        return LOGIN_UNAVAILABLE, 503


@router.get("/api/tg_login")
async def tg_login(request: Request):
    login = await _login_by_telegram(dict(request.query_params))
    # обновление страницы после входа: работает уже выданная сессия, новая не выдаётся
    if not isinstance(login, int) and not is_owner_session(request.cookies.get(COOKIE_NAME)):
        message, status = login
        return HTMLResponse(
            _login_error(message), status_code=status,
        )
    resp = RedirectResponse(url=_after_login(request), status_code=303)
    if isinstance(login, int):
        _set_session_cookie(resp, login)
    return resp


def _logout_failed(message: str) -> str:
    return _NOTICE.replace("__TITLE__", "Выход не записан").replace("__MSG__", message)


@router.post("/api/logout", response_model=None)
async def logout(request: Request):
    """Только POST со страницы дашборда: GET-выход позволял чужому сайту разлогинить владельца
    картинкой или ссылкой."""
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    try:
        await close_session(request.cookies.get(COOKIE_NAME))
        resp: Response = RedirectResponse(url="/login", status_code=303)
    except closed_sessions.SessionCheckUnavailable:
        resp = HTMLResponse(_logout_failed(LOGOUT_NOT_SAVED), status_code=503)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@router.get("/api/logout-all", response_model=None)
async def logout_all_confirm(request: Request) -> Response:
    if (denied := owner_or_redirect(request)) is not None:
        return denied
    return HTMLResponse(_LOGOUT_ALL)


@router.post("/api/logout-all", response_model=None)
async def logout_all(request: Request) -> Response:
    """Закрыть все входы: дашборд и Пульт, на всех устройствах."""
    if (denied := same_origin_or_403(request) or owner_or_redirect(request)) is not None:
        return denied
    try:
        await closed_sessions.close_all()
    except closed_sessions.SessionCheckUnavailable:
        return HTMLResponse(_logout_failed(LOGOUT_ALL_FAILED), status_code=503)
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
