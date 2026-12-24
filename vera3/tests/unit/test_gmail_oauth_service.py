"""Gmail re-connect: обмен code → refresh вынесен в `gmail_oauth_service`,
маршрут рисует страницу по исходу (весь путь — test_gmail_reconnect). Google
подменён MockTransport'ом — в сеть тест не ходит."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from dashboard import gmail_oauth_service as svc
from dashboard.gmail_oauth import _outcome_page
from dashboard.google_consent import Consent

_REAL_CLIENT = httpx.AsyncClient
GRANTED = Consent(generation=0, subject=0, verifier="v")


def _google(token_status: int = 200, token: dict | None = None,
            info_status: int = 200, info: dict | None = None):
    token = token if token is not None else {
        "refresh_token": "r1", "access_token": "a1",
        "scope": "https://www.googleapis.com/auth/gmail.modify openid"}
    info = info if info is not None else {"email": "box@example.com", "email_verified": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(token_status, json=token)
        return httpx.Response(info_status, json=info)

    def factory(*_a, **kw):
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)

    return patch.object(svc.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_connected_saves_encrypted_token(sqlite_db):
    save = AsyncMock()
    with _google(), patch.object(svc, "save_gmail_refresh_token", save):
        out = await svc.complete_gmail_oauth("c", GRANTED)
    assert out.kind == "connected" and out.detail == "bo…x@example.com"
    email, enc = save.await_args.args
    assert email == "box@example.com" and enc != "r1" and save.await_args.kwargs == {"can_mark": True, "generation": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(("google", "kind"), [
    ({"token_status": 400}, "exchange_failed"),
    ({"token": {"access_token": "a", "scope": svc.MODIFY}}, "no_refresh_token"),
    ({"token": {"refresh_token": "r", "access_token": "a", "scope": "openid email"}},
     "no_gmail_scope"),
    ({"token": {"refresh_token": "r", "access_token": "a", "scope": svc.READONLY}}, "no_gmail_scope"),
    ({"info_status": 401}, "userinfo_failed"),
    ({"info": {}}, "userinfo_failed"),
    ({"info": {"email": "box@example.com"}}, "userinfo_failed"),
    ({"info": {"email": "me@itstep.org", "email_verified": True}}, "work_mailbox"),
])
async def test_failures_never_save(google, kind, sqlite_db):
    save = AsyncMock()
    with _google(**google), patch.object(svc, "save_gmail_refresh_token", save):
        out = await svc.complete_gmail_oauth("c", GRANTED)
    assert out.kind == kind
    save.assert_not_awaited()


@pytest.mark.parametrize(("outcome", "status", "needle"), [
    (svc.GmailOAuthOutcome("exchange_failed", "<b>x</b>", 400), 400, "обмен кода: 400"),
    (svc.GmailOAuthOutcome("no_refresh_token"), 400, "нет refresh_token"),
    (svc.GmailOAuthOutcome("no_gmail_scope"), 400, "Не выдан доступ к Gmail"),
    (svc.GmailOAuthOutcome("userinfo_failed", status=401), 400, "не подтвердил адрес"),
    (svc.GmailOAuthOutcome("wrong_mailbox", "bo…x@example.com"), 400, "bo…x@example.com"),
    (svc.GmailOAuthOutcome("work_mailbox"), 400, "рабочий ящик IT STEP"),
    (svc.GmailOAuthOutcome("google_unavailable"), 502, "Google не ответил"),
    (svc.GmailOAuthOutcome("superseded"), 403, "уже не действует"),
    (svc.GmailOAuthOutcome("connected", "bo…x@example.com"), 200, "bo…x@example.com"),
])
def test_each_outcome_has_a_page(outcome, status, needle):
    page = _outcome_page(outcome)
    text = page.body.decode()
    assert page.status_code == status and needle in text and "<b>x</b>" not in text
