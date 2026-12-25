"""Only synthetic accounts, a local ASGI dashboard and a strict fake Google."""
from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest
from dashboard import auth, calendar_oauth
from dashboard import gmail_oauth_service as gmail
from dashboard import google_consent as consent
from dashboard.app import app
from dashboard.console import secrets_repo
from dashboard.console.vera.hub_admin import vera_hub_admin
from sqlalchemy import select
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.hub import google_calendar as cal
from vera_shared.inbox import owner_actions

pytestmark = pytest.mark.asyncio
BASE = "https://dashboard.invalid"
CALLBACK = "/api/gmail/oauth/callback"
START = "/api/calendar/start"
LINK = "/sources/calendar/connect"
EMAIL = "example@example.test"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("DASHBOARD_BASE_URL", BASE)
    monkeypatch.setattr(consent, "CLIENT_ID", "synthetic")
    monkeypatch.setattr(consent, "CLIENT_SECRET", "test")
    monkeypatch.setattr(consent, "REDIRECT_URI", BASE + CALLBACK)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


def state_of(url, kind):
    """The same fields signed for another flow."""
    return auth.sign(kind + ":" + auth.read_signed(url.params["state"]).split(":", 1)[1])


async def _start(browser):
    browser.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
    bridge = await browser.get(LINK)
    assert bridge.status_code == 303 and bridge.headers["location"] == START
    result = await browser.get(START)
    assert result.status_code == 307 and result.headers["cache-control"] == "no-store"
    assert "HttpOnly" in result.headers["set-cookie"] and "Secure" in result.headers["set-cookie"]
    url = httpx.URL(result.headers["location"])
    assert url.host == "accounts.google.com"
    params = url.params
    assert params["redirect_uri"] == BASE + CALLBACK
    assert params["include_granted_scopes"] == "false" and params["access_type"] == "offline"
    assert params["code_challenge_method"] == "S256"
    assert set(params["scope"].split()) == {cal.CALENDAR_SCOPE, cal.EMAIL_SCOPE, "openid"}
    assert params["state"].startswith("calendaroauth:")
    return params


async def test_owner_link_and_calendar_state_are_isolated(configured, monkeypatch, sqlite_db):
    async with configured as browser:
        assert (await browser.get(START)).status_code == 401
        assert "accounts.google.com" not in (await browser.get(LINK)).text
        params = await _start(browser)
        gmail_start = httpx.URL((await browser.get("/api/gmail/start")).headers["location"])
        assert "gmail.modify" in gmail_start.params["scope"] and "calendar" not in gmail_start.params["scope"]
        assert gmail_start.params["state"].startswith("gmailoauth:")
        # The Gmail state never opens the Calendar branch, and the cookies are separate.
        assert (await browser.get(CALLBACK, params={"state": state_of(gmail_start, "calendaroauth"),
                                                    "code": "x"})).status_code == 403
        state = params["state"]
        assert (await browser.get(CALLBACK, params={"state": state, "error": "denied"})).status_code == 400
        for bad in (state + "x", auth.sign("calendaroauth:0:0:0:" + params["code_challenge"])):
            assert (await browser.get(CALLBACK, params={"state": bad, "code": "x"})).status_code == 403
        await _start(browser)  # another tab's verifier
        assert (await browser.get(CALLBACK, params={"state": state, "code": "x"})).status_code == 403
        browser.cookies.clear()
        assert (await browser.get(CALLBACK, params={"state": state, "code": "x"})).status_code == 401
        monkeypatch.setattr(consent, "CLIENT_ID", "")
        browser.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        assert (await browser.get(START)).status_code == 503
        assert await secrets_repo.read(cal.SECRET_NAME) is None


async def test_calendar_never_changes_gmail_or_installs_unverified_grants(configured, monkeypatch, sqlite_db, caplog):
    encrypted = encrypt("mail-only")
    async with get_session() as db:
        db.add(GmailAccountRow(email=EMAIL, refresh_token_enc=encrypted))
        db.add(HubUpstreamRow(project="personal", slug="google", title="g", transport="http",
                              url="http://mcp:8000/mcp/google-hub", auth_kind="bearer", enabled=False))
    upstream = (await vera_hub_admin())["upstreams"][0]
    assert upstream["calendar_setup_url"] == BASE + LINK and upstream["setup_url"] == "/api/gmail/start"
    assert not upstream["enabled"]

    def provider(request):
        if request.method == "POST":
            assert str(request.url) == cal.TOKEN_URL
            form = parse_qs(request.content.decode())
            assert form["redirect_uri"] == [BASE + CALLBACK]
            assert consent.challenge(form["code_verifier"][0]) == params["code_challenge"]
            if token_status != 200:
                return httpx.Response(token_status, json={
                    "error": "invalid_client", "error_description": "secret-provider-detail",
                })
            return httpx.Response(200, json={"access_token": "access", "refresh_token": refresh, "scope": scope})
        assert request.method == "GET" and request.headers["Authorization"] == "Bearer access"
        if request.url.host == "openidconnect.googleapis.com":
            return httpx.Response(200, json={"email": email, "email_verified": True})
        assert str(request.url).split("?")[0] == cal.EVENTS_URL and request.url.params["fields"] == "kind"
        return httpx.Response(probe, json=probe_body)

    monkeypatch.setattr(calendar_oauth, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider)))
    allowed = " ".join(cal.SCOPES)
    disabled = {"error": {"details": [{"reason": "SERVICE_DISABLED", "message": "secret-provider-detail"}]}}
    async with configured as browser:
        for case in (
            (gmail.MODIFY, "denied", EMAIL, 200, 200, {}, 400, "calendar_scope_missing"),
            (allowed + " https://www.googleapis.com/auth/calendar", "wide", EMAIL,
             200, 200, {}, 400, "unexpected_scopes"),
            (allowed, "", EMAIL, 200, 200, {}, 400, "offline_grant_missing"),
            (allowed, "work", "alias@itstep.org", 200, 200, {}, 400, "account_outside_personal"),
            (allowed, "inactive", EMAIL, 200, 403, {}, 400, "calendar_probe"),
            (allowed, "inactive", EMAIL, 200, 403, disabled, 400, "calendar_api_disabled"),
            (allowed, "inactive", EMAIL, 401, 200, {}, 400, "oauth_client"),
            (allowed, "calendar-only", EMAIL, 200, 200, {"kind": "calendar#events"}, 200, None),
        ):
            scope, refresh, email, token_status, probe, probe_body, expected, reason = case
            caplog.clear()
            params = await _start(browser)
            result = await browser.get(CALLBACK, params={"state": params["state"], "code": "code"})
            assert result.status_code == expected
            assert EMAIL not in result.text and "calendar-only" not in result.text
            assert "secret-provider-detail" not in result.text + caplog.text
            if reason:
                assert reason in caplog.text and calendar_oauth._REJECTIONS[reason] in result.text
            assert (await secrets_repo.read(cal.SECRET_NAME) is not None) == (expected == 200)
        replay = await browser.get(CALLBACK, params={"state": params["state"], "code": "code"})
        assert replay.status_code == 403
    [made] = await owner_actions.recent()  # one for the only success
    assert (made.system, made.account, made.params) == ("google", EMAIL, {"scope": "calendar"})
    stored, _ = await secrets_repo.read(cal.SECRET_NAME)
    assert EMAIL not in stored and "calendar-only" not in stored
    assert json.loads(decrypt(stored)) == {"email": EMAIL, "refresh": "calendar-only"}
    async with get_session() as db:
        assert (await db.scalars(select(GmailAccountRow.refresh_token_enc))).all() == [encrypted]
