"""Owner consent for the primary Calendar, using the registered dashboard redirect."""
from __future__ import annotations

import json
import logging

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse
from vera_shared.crypto import encrypt
from vera_shared.hub import google_calendar as cal
from vera_shared.inbox.own_grants import remember_grant
from vera_shared.timeutil import utc_naive_now

from dashboard import auth
from dashboard import google_consent as consent
from dashboard.console import secrets_repo
from dashboard.ui.shell import standalone_html

log = logging.getLogger(__name__)
_REJECTIONS = {
    "code_exchange": "Google не подтвердил обмен кода. Начните подключение по новой ссылке.",
    "oauth_client": "Google отклонил настройки подключения Веры. Нужна проверка на стороне Веры.",
    "calendar_scope_missing": "Google не выдал разрешение на чтение Календаря.",
    "unexpected_scopes": "Google вернул другой набор разрешений. Нужна проверка подключения Веры.",
    "offline_grant_missing": "Google не выдал разрешение для чтения Календаря в фоне.",
    "identity_unverified": "Google не подтвердил аккаунт для чтения Календаря.",
    "account_outside_personal": "Выбран рабочий аккаунт. Для этого подключения нужен личный аккаунт.",
    "calendar_api_disabled": "Google Calendar API выключен в проекте приложения Веры.",
    "calendar_probe": "Google отклонил проверку чтения основного календаря. Нужна проверка подключения Веры.",
}


class _GrantRejected(Exception):
    def __init__(self, reason: str, upstream_status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.upstream_status = upstream_status


def _error(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _calendar_api_disabled(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return False
    error = _error(response).get("error")
    if not isinstance(error, dict):
        return False
    for field in ("errors", "details"):
        entries = error.get(field)
        if isinstance(entries, list) and any(
            isinstance(entry, dict) and entry.get("reason") in ("accessNotConfigured", "SERVICE_DISABLED")
            for entry in entries
        ):
            return True
    return False


def _page(message: str, status: int) -> HTMLResponse:
    return HTMLResponse(standalone_html("Google Календарь", f"<h1>Google Календарь</h1><p>{message}</p>"),
                        status_code=status, headers=consent.HEADERS)


async def calendar_start(request: Request):
    auth.require_owner(request, request.cookies.get(auth.COOKIE_NAME))
    if not consent.configured():
        return _page("Подключение пока недоступно.", 503)
    return consent.start_consent(consent.CALENDAR, " ".join(cal.SCOPES),
                                 await secrets_repo.generation(cal.SECRET_NAME))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False)


async def _exchange(client: httpx.AsyncClient, code: str, verifier: str) -> tuple[str, str]:
    """The encrypted grant and the account it belongs to."""
    token = await consent.exchange_code(client, code, verifier)
    if token.status_code != 200:
        provider_error = _error(token).get("error")
        reason = "oauth_client" if provider_error in ("invalid_client", "unauthorized_client") else "code_exchange"
        raise _GrantRejected(reason, token.status_code)
    data = token.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid Google token response")
    scope = data.get("scope")
    if not isinstance(scope, str) or cal.CALENDAR_SCOPE not in scope.split():
        raise _GrantRejected("calendar_scope_missing")
    if not cal.calendar_scopes_ok(scope):
        raise _GrantRejected("unexpected_scopes")
    access, refresh = data.get("access_token"), data.get("refresh_token")
    if not all(isinstance(t, str) and t for t in (access, refresh)):
        raise _GrantRejected("offline_grant_missing")
    status, email = await consent.verified_email(client, access)
    if email is None:
        raise _GrantRejected("identity_unverified", status)
    if not await cal.personal_calendar_account(email):
        raise _GrantRejected("account_outside_personal")
    # Ensure Calendar API is available before replacing a good grant. No event fields.
    probe = await client.get(cal.EVENTS_URL, headers={"Authorization": f"Bearer {access}"},
                             params={"maxResults": 1, "fields": "kind"})
    if probe.status_code != 200:
        reason = "calendar_api_disabled" if _calendar_api_disabled(probe) else "calendar_probe"
        raise _GrantRejected(reason, probe.status_code)
    return encrypt(json.dumps({"refresh": refresh, "email": email})), email


async def calendar_callback(request: Request) -> HTMLResponse:
    qp = request.query_params
    granted = consent.read_consent(request, consent.CALENDAR)
    if granted is None:
        return _page("Ссылка устарела. Начните подключение Календаря заново.", 403)
    if qp.get("error") or not qp.get("code"):
        return _page("Разрешение на чтение не получено. Gmail сохранён.", 400)
    try:
        async with _client() as client:
            encrypted, email = await _exchange(client, qp["code"], granted.verifier)
    except _GrantRejected as rejected:
        log.warning("Calendar OAuth rejected: %s (upstream HTTP %s)", rejected.reason, rejected.upstream_status)
        status = 502 if rejected.upstream_status == 429 or (rejected.upstream_status or 0) >= 500 else 400
        return _page(_REJECTIONS[rejected.reason], status)
    except (httpx.HTTPError, ValueError):
        log.warning("Calendar OAuth provider response unavailable or invalid")
        return _page("Сервис Google временно недоступен. Повторите подключение позже.", 502)
    if not await secrets_repo.write_if(cal.SECRET_NAME, encrypted, utc_naive_now(), granted.generation):
        return _page("Календарь уже переподключён в другой вкладке.", 409)
    await remember_grant(email, "calendar")
    response = _page("Чтение основного календаря подключено. Можно закрыть вкладку.", 200)
    consent.forget_consent(response, consent.CALENDAR)
    return response
