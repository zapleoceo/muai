"""Owner consent for the primary Calendar, using the registered dashboard redirect."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from vera_shared.crypto import encrypt
from vera_shared.hub import google_calendar as cal
from vera_shared.timeutil import utc_naive_now

from dashboard import auth
from dashboard import gmail_oauth_service as oauth
from dashboard.console import secrets_repo
from dashboard.ui.shell import standalone_html

PREFIX = "calendaroauth:"
_COOKIE = "__Host-vera_calendar_pkce"
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _page(message: str, status: int) -> HTMLResponse:
    return HTMLResponse(standalone_html("Google Календарь", f"<h1>Google Календарь</h1><p>{message}</p>"),
                        status_code=status, headers=_HEADERS)


async def calendar_start(request: Request):
    auth.require_owner(request, request.cookies.get(auth.COOKIE_NAME))
    if not oauth.gmail_oauth_configured():
        return _page("Подключение пока недоступно.", 503)
    verifier = secrets.token_urlsafe(48)
    challenge = _challenge(verifier)
    generation = await secrets_repo.generation(cal.SECRET_NAME)
    state = auth.sign(f"{PREFIX}{int(time.time())}:{generation}:{challenge}")
    params = urlencode({
        "response_type": "code", "client_id": oauth.CLIENT_ID, "redirect_uri": oauth.REDIRECT_URI,
        "scope": " ".join(cal.SCOPES), "access_type": "offline", "prompt": "select_account consent",
        "include_granted_scopes": "false", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + params,
                                headers=_HEADERS)
    response.set_cookie(_COOKIE, verifier, max_age=auth.OAUTH_STATE_TTL_S,
                        secure=True, httponly=True, samesite="lax", path="/")
    return response


def _generation(state: str, verifier: str) -> int | None:
    parts = (auth.read_signed(state) or "").split(":")
    if len(parts) != 4 or parts[0] != "calendaroauth" or not verifier:
        return None
    if not secrets.compare_digest(parts[3], _challenge(verifier)):
        return None
    if not 0 <= time.time() - int(parts[1]) <= auth.OAUTH_STATE_TTL_S:
        return None
    return int(parts[2])


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False)


async def _exchange(client: httpx.AsyncClient, code: str, verifier: str) -> str | None:
    token = await client.post(cal.TOKEN_URL, data={
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "client_id": oauth.CLIENT_ID, "client_secret": oauth.CLIENT_SECRET,
        "redirect_uri": oauth.REDIRECT_URI,
    })
    data = token.json() if token.status_code == 200 else None
    if not isinstance(data, dict) or not cal.calendar_scopes_ok(data.get("scope")):
        return None
    access, refresh = data.get("access_token"), data.get("refresh_token")
    if not all(isinstance(t, str) and t for t in (access, refresh)):
        return None
    headers = {"Authorization": f"Bearer {access}"}
    info = await client.get("https://openidconnect.googleapis.com/v1/userinfo", headers=headers)
    profile = info.json() if info.status_code == 200 else None
    if not isinstance(profile, dict) or profile.get("email_verified") is not True:
        return None
    email = profile.get("email")
    if not isinstance(email, str) or not await cal.personal_calendar_account(email):
        return None
    # Ensure Calendar API is available before replacing a good grant. No event fields.
    probe = await client.get(cal.EVENTS_URL, headers=headers, params={"maxResults": 1, "fields": "kind"})
    if probe.status_code != 200:
        return None
    return encrypt(json.dumps({"refresh": refresh, "email": email}))


async def calendar_callback(request: Request) -> HTMLResponse:
    auth.require_owner(request, request.cookies.get(auth.COOKIE_NAME))
    qp = request.query_params
    verifier = request.cookies.get(_COOKIE, "")
    generation = _generation(qp.get("state", ""), verifier)
    if generation is None:
        return _page("Ссылка устарела. Начните подключение Календаря заново.", 403)
    if qp.get("error") or not qp.get("code"):
        return _page("Разрешение на чтение не получено. Gmail сохранён.", 400)
    try:
        async with _client() as client:
            encrypted = await _exchange(client, qp["code"], verifier)
    except (httpx.HTTPError, ValueError):
        return _page("Сервис Google временно недоступен. Повторите подключение позже.", 502)
    if not encrypted:
        return _page("Не удалось проверить доступ. Выберите личный аккаунт и разрешите чтение Календаря.", 400)
    if not await secrets_repo.write_if(cal.SECRET_NAME, encrypted, utc_naive_now(), generation):
        return _page("Календарь уже переподключён в другой вкладке.", 409)
    response = _page("Чтение основного календаря подключено. Можно закрыть вкладку.", 200)
    response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response
