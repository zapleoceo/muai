"""Owner-facing permission choices for Telegram, with an in-process dashboard and no real account."""
from __future__ import annotations

import httpx
import pytest
from dashboard import room_oauth_routes
from dashboard.app import app as dashboard_app
from dashboard.auth import issue_session
from telegram_duet_support import SECRET, authorize, query, register, synthetic_app
from vera_mcp.room_oauth import RoomOAuthProvider
from vera_shared import telegram_duet as duet


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_send", [False, True])
async def test_owner_consent_displays_telegram_and_persists_only_selected_rights(monkeypatch, sqlite_db, allow_send):
    async with synthetic_app(monkeypatch) as oauth:
        client_id = await register(oauth)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        ticket = (await authorize(oauth, client_id))["ticket"][0]

        async def forward(method, *, ticket, actor=None, source_kind=None, allow_telegram_send=False):
            headers = {"X-Internal-Secret": SECRET}
            if method == "GET":
                return await oauth.get("/oauth/internal/consent", params={"ticket": ticket}, headers=headers)
            return await oauth.post("/oauth/internal/consent", headers=headers,
                                    json={"ticket": ticket, "actor": actor, "source_kind": source_kind,
                                          "allow_telegram_send": allow_telegram_send})

        monkeypatch.setattr(room_oauth_routes, "_internal", forward)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dashboard_app),
                                     base_url=duet.OAUTH_ORIGIN) as dashboard:
            path = "/room/oauth/consent"
            assert (await dashboard.get(path, params={"ticket": ticket})).status_code == 401
            cookie, _ = issue_session()
            dashboard.cookies.set("vera3_session", cookie)
            page = await dashboard.get(path, params={"ticket": ticket})
            assert page.status_code == 200 and "Claude Duet" in page.text
            assert "search messages" in page.text and "personal memory" not in page.text
            assert "type='checkbox' name='allow_telegram_send'" in page.text and "checked" not in page.text
            assert "Writes as" not in page.text and "name='source_kind'" not in page.text
            assert "type='checkbox' name='allow_telegram_direct'" in page.text
            assert "type='checkbox' name='allow_telegram_rules'" in page.text
            form = {"actor": duet.ACTOR, "ticket": ticket}
            if allow_send:
                form["allow_telegram_send"] = "yes"
            assert (await dashboard.post(path, data=form, headers={"Origin": "https://wrong.example"})).status_code == 403
            result = await dashboard.post(path, data=form, headers={"Origin": duet.OAUTH_ORIGIN})
            assert result.status_code == 303
        provider = RoomOAuthProvider()
        registered = await provider.get_client(client_id)
        code = (query(result.headers["location"])["code"])[0]
        grant = await provider.load_authorization_code(registered, code)
        assert grant.subject == duet.ACTOR and grant.resource == duet.RESOURCE
        base = {duet.READ, duet.SEARCH}
        assert set(grant.scopes) == (base | {duet.SEND} if allow_send else base)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["human", "service", "test"])
async def test_telegram_consent_refuses_any_writer_role_but_agent(monkeypatch, sqlite_db, kind):
    async with synthetic_app(monkeypatch) as oauth:
        client_id = await register(oauth)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        ticket = (await authorize(oauth, client_id))["ticket"][0]
        headers = {"X-Internal-Secret": SECRET}
        refused = await oauth.post("/oauth/internal/consent", headers=headers,
                                   json={"ticket": ticket, "actor": duet.ACTOR, "source_kind": kind})
        assert refused.status_code == 400 and refused.json() == {"error": "invalid_source_kind"}
        accepted = await oauth.post("/oauth/internal/consent", headers=headers,
                                    json={"ticket": ticket, "actor": duet.ACTOR, "source_kind": "agent"})
        assert accepted.status_code == 200
    provider = RoomOAuthProvider()
    code = query(accepted.json()["redirect_uri"])["code"][0]
    grant = await provider.load_authorization_code(await provider.get_client(client_id), code)
    assert grant.subject == duet.ACTOR and grant.resource == duet.RESOURCE


@pytest.mark.asyncio
@pytest.mark.parametrize("rules", [False, True])
async def test_rules_scope_only_with_its_own_box_called_directly(monkeypatch, sqlite_db, rules):
    async with synthetic_app(monkeypatch) as oauth:
        client_id = await register(oauth)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        ticket = (await authorize(oauth, client_id))["ticket"][0]
        provider = RoomOAuthProvider()
        url = await provider.approve_pending(ticket, duet.ACTOR, allow_telegram_rules=rules)
        code = query(url)["code"][0]
        grant = await provider.load_authorization_code(await provider.get_client(client_id), code)
    expected = {duet.READ, duet.SEARCH} | ({duet.RULES} if rules else set())
    assert set(grant.scopes) == expected
