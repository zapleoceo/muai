"""Вход и выход пульта; `/console-sso` живёт на домене дашборда, остальное — на my.zapleo.com."""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from dashboard.auth import COOKIE_NAME, is_owner_session
from dashboard.console import session
from dashboard.console.pages import SECURITY_HEADERS, login_page
from dashboard.csrf import same_origin_or_403

router = APIRouter()


@router.get("/console-sso", response_model=None)
async def console_sso(state: str,
                      owner_cookie: str | None = Cookie(default=None, alias=COOKIE_NAME),
                      ) -> Response:
    if not session.is_state(state):
        return JSONResponse({"error": "bad state"}, status_code=400)
    if not is_owner_session(owner_cookie):
        resp = RedirectResponse("/login", status_code=303)
        resp.set_cookie(session.SSO_STATE_COOKIE, state, max_age=session.NONCE_TTL_S,
                        httponly=True, secure=True, samesite="lax", path="/")
        return resp
    code = session.issue_code(state)
    resp = RedirectResponse(f"{session.console_base_url()}/auth/callback?code={code}",
                            status_code=303)
    resp.delete_cookie(session.SSO_STATE_COOKIE, path="/")
    return resp


@router.get("/console/login")
async def console_login() -> RedirectResponse:
    nonce = secrets.token_urlsafe(24)
    resp = RedirectResponse(
        f"{session.dashboard_base_url()}/console-sso?state={session.state_of(nonce)}",
        status_code=303)
    resp.set_cookie(session.NONCE_COOKIE, nonce, max_age=session.NONCE_TTL_S, httponly=True,
                    secure=True, samesite="lax", path="/")
    return resp


@router.get("/console/auth/callback", response_model=None)
async def console_callback(
        code: str,
        nonce: str | None = Cookie(default=None, alias=session.NONCE_COOKIE)) -> Response:
    if not nonce or not session.code_matches(code, nonce):
        return HTMLResponse(login_page("Вход не подтверждён или устарел.", base="../"),
                            status_code=403, headers=SECURITY_HEADERS)
    resp = RedirectResponse("../", status_code=303)
    session.set_session(resp)
    resp.delete_cookie(session.NONCE_COOKIE, path="/")
    return resp


@router.post("/console/logout", response_model=None)
async def console_logout(request: Request) -> Response:
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(session.CONSOLE_COOKIE, path="/")
    return resp
