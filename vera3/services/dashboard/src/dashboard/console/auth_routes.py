"""Вход и выход пульта; `/console-sso` живёт на домене дашборда, остальное — на my.zapleo.com."""
from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from dashboard import closed_sessions
from dashboard.auth import (
    COOKIE_NAME,
    LOGOUT_ALL_FAILED,
    is_owner_session,
    session_claims,
)
from dashboard.console import direct_login, session, sso_repo
from dashboard.console.pages import SECURITY_HEADERS, callback_page
from dashboard.csrf import same_origin_or_403

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/console-sso", response_model=None)
async def console_sso(state: str,
                      owner_cookie: str | None = Cookie(default=None, alias=COOKIE_NAME),
                      ) -> Response:
    if not session.is_state(state):
        return JSONResponse({"error": "bad state"}, status_code=400)
    if direct_login.login_hosts():
        # вход пульта переехал на свой домен: старый адрес только отправляет туда
        return RedirectResponse(f"{session.console_base_url()}/login", status_code=303)
    owner = session_claims(owner_cookie)
    if owner is None or not is_owner_session(owner_cookie):
        resp = RedirectResponse("/login", status_code=303)
        resp.set_cookie(session.SSO_STATE_COOKIE, state, max_age=session.NONCE_TTL_S,
                        httponly=True, secure=True, samesite="lax", path="/")
        return resp
    code = session.issue_code(state, *owner)
    resp = RedirectResponse(f"{session.console_base_url()}/auth/callback#code={code}",
                            status_code=303)
    resp.delete_cookie(session.SSO_STATE_COOKIE, path="/")
    return resp


@router.get("/console/login")
async def console_login(request: Request) -> Response:
    if direct_login.is_direct_host(request):
        return direct_login.widget_page()
    nonce = secrets.token_urlsafe(24)
    resp = RedirectResponse(
        f"{session.dashboard_base_url()}/console-sso?state={session.state_of(nonce)}",
        status_code=303)
    resp.set_cookie(session.NONCE_COOKIE, nonce, max_age=session.NONCE_TTL_S, httponly=True,
                    secure=True, samesite="lax", path="/")
    return resp


@router.get("/console/auth/callback", response_class=HTMLResponse)
async def console_callback_page() -> HTMLResponse:
    return HTMLResponse(callback_page(), headers=SECURITY_HEADERS)


class CodeBody(BaseModel):
    code: str = Field(min_length=1, max_length=512)


@router.post("/console/auth/callback", response_model=None)
async def console_callback(
        body: CodeBody, request: Request,
        nonce: str | None = Cookie(default=None, alias=session.NONCE_COOKIE)) -> Response:
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    login = session.code_login(body.code, nonce) if nonce else None
    if login is None:
        return JSONResponse({"error": "code rejected"}, status_code=403)
    try:
        first = await sso_repo.redeem(body.code)
        login_at = await closed_sessions.admit(*login) if first else None
    except (SQLAlchemyError, OSError, session.SessionCheckUnavailable):
        log.exception("console sso redemption failed")
        return JSONResponse({"error": "login unavailable"}, status_code=503)
    if not first:
        return JSONResponse({"error": "code already used"}, status_code=403)
    if login_at is None:
        return JSONResponse({"error": "code rejected"}, status_code=403)
    resp = JSONResponse({"ok": True})
    session.set_session(resp, login_at)
    resp.delete_cookie(session.NONCE_COOKIE, path="/")
    return resp


@router.post("/console/logout", response_model=None)
async def console_logout(request: Request) -> Response:
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    # куку удаляем в любом случае; без записи отзыва — честный 503, а не «вышел»
    try:
        await session.revoke(request.cookies.get(session.CONSOLE_COOKIE))
        resp = JSONResponse({"ok": True})
    except session.SessionCheckUnavailable:
        resp = JSONResponse({"detail": "выход не записан: проверка входа недоступна"}, status_code=503)
    resp.delete_cookie(session.CONSOLE_COOKIE, path="/")
    return resp


@router.post("/console/logout-all", response_model=None)
async def console_logout_all(request: Request) -> Response:
    """Закрыть все входы: Пульт и дашборд, на всех устройствах. Без записи в базу входы остаются."""
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    try:
        claims = await session.active_session(request.cookies.get(session.CONSOLE_COOKIE))
        if claims is None:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        await closed_sessions.close_all(claims[0])
    except session.SessionCheckUnavailable:
        return JSONResponse({"detail": LOGOUT_ALL_FAILED}, status_code=503)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(session.CONSOLE_COOKIE, path="/")
    return resp
