"""Login/logout routes — pairs with the auth/session logic in `auth.py`."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from dashboard.auth import (
    COOKIE_NAME,
    OWNER_ID,
    get_bot_username,
    is_owner_session,
    issue_session,
    verify_telegram_auth,
)
from dashboard.console import direct_login, sso_repo
from dashboard.console.session import SSO_STATE_COOKIE, is_state
from dashboard.csrf import same_origin_or_403
from dashboard.render import _AUTH_ERROR, _LOGIN_HTML, FAVICON_LINKS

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


@router.get("/dashboard-sso", response_model=None)
async def dashboard_sso(code: str, next: str = "/"):
    """Приём кода моста из пульта: один раз, минута; открывает сессию дашборда."""
    if not direct_login.dashboard_code_ok(code) or not await sso_repo.redeem(code):
        return HTMLResponse("Код входа не принят", status_code=403, headers={"Cache-Control": "no-store"})
    resp = RedirectResponse(direct_login.safe_next(next), status_code=303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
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
        return "Вход сейчас недоступен, попробуйте позже", 503
    return None if first else ("Эта ссылка входа уже использована, войдите ещё раз", 403)


@router.get("/api/tg_login")
async def tg_login(request: Request):
    refusal = await _login_refusal(dict(request.query_params))
    # обновление страницы после входа: работает уже выданная сессия, новая не выдаётся
    if refusal and not is_owner_session(request.cookies.get(COOKIE_NAME)):
        message, status = refusal
        return HTMLResponse(
            _AUTH_ERROR.replace("__MSG__", message).replace("__FAVICON__", FAVICON_LINKS),
            status_code=status,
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
