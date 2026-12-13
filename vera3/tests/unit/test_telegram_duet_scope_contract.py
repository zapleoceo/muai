"""What each consent and refresh can grant on /mcp/telegram (synthetic client, no real tokens)."""
from __future__ import annotations

import pytest
from telegram_duet_support import connect, register, synthetic_app
from vera_shared import telegram_duet as duet

pytestmark = pytest.mark.asyncio
WITHOUT_SENDING = {duet.READ, duet.SEARCH, duet.RULES}


async def refresh(client, client_id, token, scope=None):
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token,
            "resource": duet.RESOURCE}
    if scope is not None:
        data["scope"] = scope
    return await client.post("/token", data=data)


async def test_an_old_refresh_token_never_gains_the_new_scopes(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        old = await connect(client, client_id, scopes=[duet.READ, duet.SEARCH, duet.SEND])
        assert set(old["scope"].split()) == {duet.READ, duet.SEARCH, duet.SEND}
        for wider in (duet.DIRECT, duet.RULES, " ".join(duet.SCOPES)):
            asked = await refresh(client, client_id, old["refresh_token"], wider)
            assert asked.status_code == 400 and asked.json()["error"] == "invalid_scope"
        same = await refresh(client, client_id, old["refresh_token"])
        assert same.status_code == 200
        assert set(same.json()["scope"].split()) == {duet.READ, duet.SEARCH, duet.SEND}


async def test_consent_without_any_choice_grants_no_sending(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        plain = await connect(client, client_id, scopes=duet.SCOPES, send=False, direct=False)
        assert set(plain["scope"].split()) == WITHOUT_SENDING


@pytest.mark.parametrize(("send", "direct", "expected"), [
    (True, False, WITHOUT_SENDING | {duet.SEND}),
    (False, True, WITHOUT_SENDING | {duet.DIRECT}),
    (True, True, set(duet.SCOPES)),
])
async def test_direct_sending_comes_only_from_its_own_checkbox(monkeypatch, sqlite_db,
                                                               send, direct, expected):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        granted = await connect(client, client_id, scopes=duet.SCOPES, send=send, direct=direct)
        assert set(granted["scope"].split()) == expected
