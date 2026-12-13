"""Exercise independent subject, consent, resource, scopes and revocation without any live service."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, update
from telegram_duet_support import (
    approve,
    authorize,
    bearer,
    connect,
    register,
    revoke,
    rpc,
    synthetic_app,
)
from vera_mcp.oauth_realms import MEMORY_RESOURCE
from vera_mcp.room_oauth_config import RESOURCE as ROOM_RESOURCE
from vera_shared import telegram_duet as duet
from vera_shared.db.engine import get_session
from vera_shared.db.models_room_oauth import RoomOAuthClient, RoomOAuthGrant
from vera_shared.db.oauth_grants import grant_hash

pytestmark = pytest.mark.asyncio
DISCOVERY = "/.well-known/oauth-protected-resource/mcp/telegram"
TOOLS = {"telegram_chats", "telegram_history", "telegram_search", "telegram_send_prepare",
         "telegram_send_status", "telegram_send", "telegram_rules_list", "telegram_rule_set",
         "telegram_rule_delete"}


async def test_only_pinned_client_and_owner_selected_subject(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        assert (await client.get(DISCOVERY)).status_code == 404
        monkeypatch.setenv("TELEGRAM_DUET_SETUP", "1")
        assert (await client.get(DISCOVERY)).json()["resource"] == duet.RESOURCE
        assert (await client.post(duet.PATH, json={})).status_code == 401
        client_id = await register(client, [duet.CALLBACK, "https://claude.ai/another-callback"])
        other = await register(client)
        assert "error" in await authorize(client, client_id)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        monkeypatch.delenv("TELEGRAM_DUET_SETUP")
        metadata = (await client.get(DISCOVERY)).json()
        assert metadata["resource"] == duet.RESOURCE
        assert metadata["scopes_supported"] == duet.SCOPES
        assert "error" in await authorize(client, other)
        assert "error" in await authorize(client, client_id, callback="https://claude.ai/another-callback")
        for resource, scope in [(ROOM_RESOURCE, "room:read"), (MEMORY_RESOURCE, "memory:read")]:
            assert "error" in await authorize(client, client_id, resource=resource, scopes=[scope])

        ticket = (await authorize(client, client_id))["ticket"][0]
        assert (await approve(client, ticket, actor="dot", send=True)).status_code != 200
        assert (await approve(client, ticket, actor=duet.ACTOR)).status_code == 200
        assert (await approve(client, ticket, actor=duet.ACTOR)).status_code != 200


async def test_only_telegram_tools_no_personal_memory_room_or_office(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        token = (await connect(client, client_id))["access_token"]
        listed = await rpc(client, duet.PATH, token)
        assert listed.status_code == 200
        assert {t["name"] for t in listed.json()["result"]["tools"]} == TOOLS
        for name in ["search", "sql_query", "room_inbox", "send_as_owner"]:
            response = await rpc(client, duet.PATH, token, "tools/call", name=name, arguments={})
            assert response.json().get("error") or response.json()["result"]["isError"]
        for path in ["/mcp", "/mcp/memory", "/office/v1/tasks"]:
            assert (await rpc(client, path, token)).status_code == 401
        for other in ["r" * 40, "m" * 40, "test-duet-internal-only"]:
            assert (await rpc(client, duet.PATH, other)).status_code == 401
        monkeypatch.delenv("TELEGRAM_DUET_CLIENT_ID")
        assert (await rpc(client, duet.PATH, token)).status_code == 401


async def test_removed_registration_disables_existing_grant(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        tokens = await connect(client, client_id)
        async with get_session() as db:
            await db.execute(delete(RoomOAuthClient).where(RoomOAuthClient.client_id == client_id))
        assert (await rpc(client, duet.PATH, tokens["access_token"])).status_code == 401


async def test_separate_scopes_and_explicit_send_consent(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        read = await connect(client, client_id, send=False)
        assert set(read["scope"].split()) == {duet.READ, duet.SEARCH}
        forbidden = await rpc(client, duet.PATH, read["access_token"], "tools/call", name="telegram_send_prepare",
                              arguments={"chat_id": 22, "text": "synthetic"})
        assert forbidden.json()["result"]["isError"]
        widened = await client.post("/token", data={"grant_type": "refresh_token",
                                    "client_id": client_id, "refresh_token": read["refresh_token"],
                                    "scope": duet.READ + " " + duet.SEND, "resource": duet.RESOURCE})
        assert widened.status_code == 400
        limited = await connect(client, client_id, scopes=[duet.SEARCH], send=True)
        assert limited["scope"] == duet.SEARCH
        assert (await rpc(client, duet.PATH, limited["access_token"], "tools/call",
                          name="telegram_history", arguments={"chat_id": 22})).json()["result"]["isError"]
        assert set((await connect(client, client_id))["scope"].split()) == {
            duet.READ, duet.SEARCH, duet.SEND}
        assert duet.RULES not in (await connect(client, client_id, direct=True))["scope"].split()
        everything = await connect(client, client_id, direct=True, rules=True)
        assert set(everything["scope"].split()) == set(duet.SCOPES)


@pytest.mark.parametrize("credential", ["access_token", "refresh_token"])
async def test_revocation_closes_both_credentials(monkeypatch, sqlite_db, credential):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        first = await connect(client, client_id)
        refreshed = await client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                     "refresh_token": first["refresh_token"], "resource": duet.RESOURCE})
        assert refreshed.status_code == 200
        tokens = refreshed.json()
        assert (await rpc(client, duet.PATH, first["access_token"])).status_code == 401
        assert (await rpc(client, duet.PATH, tokens["access_token"])).status_code == 200
        assert (await revoke(client, client_id, tokens[credential])).status_code == 200
        assert (await rpc(client, duet.PATH, tokens["access_token"])).status_code == 401
        assert (await client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                  "refresh_token": tokens["refresh_token"]})).status_code == 400


async def test_sideways_subject_audience_and_expiry_are_rejected_at_use(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        other = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        for values in (
            {"actor": "other"}, {"client_id": other},
            {"data_json": json.dumps({"scopes": duet.SCOPES, "resource": MEMORY_RESOURCE})},
            {"data_json": json.dumps({"scopes": [duet.READ, "memory:read"], "resource": duet.RESOURCE})},
            {"data_json": "null"}, {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        ):
            token = (await connect(client, client_id))["access_token"]
            async with get_session() as db:
                await db.execute(update(RoomOAuthGrant).where(
                    RoomOAuthGrant.token_hash == grant_hash(token)).values(**values))
            assert (await client.post(duet.PATH, headers=bearer(token), json={})).status_code == 401
