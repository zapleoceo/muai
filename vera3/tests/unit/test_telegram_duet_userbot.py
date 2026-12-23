"""Verify the complete MCP → userbot path locally using an account double and temporary SQLite."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from ingestor_telegram import duet_dialogs, duet_direct, duet_pages
from ingestor_telegram.duet_http import router
from sqlalchemy import select
from telegram_duet_support import bearer, connect, register, revoke, rpc, synthetic_app
from telethon import functions, types
from vera_mcp import telegram_tools
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_pending, duet_usage
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.office.policy.action import Decision

pytestmark = pytest.mark.asyncio
CHAT = -22
FOREIGN = 9876
QUERY = "synthetic private search"
TEXT = "synthetic private content"
SECRET = "synthetic-approval-secret"


class TelegramDouble:
    def __init__(self):
        self.owner = 123456
        self.sends = []
        self.fail_send = False
        self.bot = False
        self.replied_to = SimpleNamespace(bot=False)
        self.account_checks = 0

    async def get_me(self):
        self.account_checks += 1
        return SimpleNamespace(id=self.owner)

    async def iter_dialogs(self):
        for peer, name in [(11, "First"), (CHAT, "Private title")]:
            yield SimpleNamespace(id=peer, name=name, input_entity=peer,
                                  entity=SimpleNamespace(bot=self.bot))

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetPeerDialogsRequest)
        peers = [types.PeerUser(11), types.PeerChat(-CHAT)]
        return SimpleNamespace(chats=[], dialogs=[SimpleNamespace(peer=p, top_message=1) for p in peers])

    async def iter_messages(self, peer, *, limit, offset_id=0, search=None):
        rows = [(FOREIGN, 6), (CHAT, 5), (11, 4), (CHAT, 3)]
        count = 0
        for chat_id, message_id in rows:
            if peer is not None and chat_id != peer or offset_id and message_id >= offset_id:
                continue
            if search and search != QUERY:
                continue
            yield SimpleNamespace(id=message_id, chat_id=chat_id, sender_id=7, out=False,
                                  raw_text=TEXT, media=None, date=datetime(2026, 1, 1, tzinfo=UTC))
            count += 1
            if limit is not None and count == limit:
                break

    async def get_messages(self, peer, *, ids):
        async def get_sender():
            return self.replied_to

        return SimpleNamespace(id=ids, get_sender=get_sender)

    async def send_message(self, peer, text, **options):
        self.sends.append((peer, text, options))
        if self.fail_send:
            raise RuntimeError(TEXT)
        return SimpleNamespace(id=42)


@asynccontextmanager
async def in_process_apps(monkeypatch):
    async with synthetic_app(monkeypatch) as public:
        client_id = await register(public)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        monkeypatch.setenv("DUET_APPROVAL_SECRET", SECRET)
        telegram = TelegramDouble()
        private_app = FastAPI()
        private_app.include_router(duet_direct.router(telegram))
        private_app.include_router(router(telegram))
        transport = httpx.ASGITransport(app=private_app)

        def local_userbot():
            return httpx.AsyncClient(transport=transport, base_url="http://test-userbot")

        actions = []

        async def allow(action):
            actions.append(action)
            return Decision(allowed=True)

        monkeypatch.setattr(telegram_tools, "userbot_client", local_userbot)
        monkeypatch.setattr(duet_dialogs, "check_action", allow)
        async with local_userbot() as private:
            yield SimpleNamespace(public=public, private=private, client_id=client_id,
                                  telegram=telegram, actions=actions)


async def prepared(apps, headers, chat_id=CHAT):
    response = await apps.private.post("/duet/prepare", json={"chat_id": chat_id, "text": TEXT},
                                       headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["pending_id"]


async def owner_approves(pending_id, notice=777):
    await duet_pending.announced(pending_id, notice)
    assert await duet_pending.decide(pending_id, notice, approve=True) == "approved"


async def execute(apps, pending_id, secret=SECRET):
    return await apps.private.post("/duet/execute", json={"pending_id": pending_id},
                                   headers={"X-Duet-Approval": secret} if secret else {})


async def invoke(apps, token, name, **args):
    result = (await rpc(apps.public, duet.PATH, token, "tools/call",
                        name="telegram_" + name, arguments=args)).json()["result"]
    assert not result.get("isError"), result
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


async def audit_rows():
    async with get_session() as db:
        return (await db.scalars(select(McpAuditRow).where(
            McpAuditRow.target_kind == duet_usage.KIND).order_by(McpAuditRow.id))).all()


async def test_all_tools_over_original_bearer_and_metadata_only_audit(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id))["access_token"]
        first = await invoke(apps, token, "chats", limit=1)
        assert first["dialogs"] == [{"chat_id": 11, "title": "First"}]
        tail = await invoke(apps, token, "chats", limit=1, after_chat_id=first["next_chat_id"])
        assert tail == {"dialogs": [{"chat_id": CHAT, "title": "Private title"}], "next_chat_id": None}
        history = await invoke(apps, token, "history", chat_id=CHAT, limit=1)
        assert [m["id"] for m in history["messages"]] == [5]
        older = await invoke(apps, token, "history", chat_id=CHAT, before_id=history["next_before_id"])
        assert [m["id"] for m in older["messages"]] == [3]
        assert {m["chat_id"] for m in (await invoke(apps, token, "search", query=QUERY))["messages"]} == {11, CHAT}
        result = await invoke(apps, token, "search", query=QUERY, chat_id=CHAT)
        assert {m["chat_id"] for m in result["messages"]} == {CHAT}

        shown = await invoke(apps, token, "send_prepare", chat_id=CHAT, text=TEXT)
        assert shown["status"] == "pending"
        assert shown["preview"] == {"chat_id": CHAT, "chat_title": "Private title",
                                    "reply_to": None, "text": TEXT}
        assert (await invoke(apps, token, "send_status", pending_id=shown["pending_id"]))["status"] == "pending"
        assert not apps.telegram.sends and not apps.actions
        await owner_approves(shown["pending_id"])
        assert (await execute(apps, shown["pending_id"])).json()["message_id"] == 42
        status = await invoke(apps, token, "send_status", pending_id=shown["pending_id"])
        assert status["status"] == "sent" and status["message_id"] == 42
        assert apps.telegram.sends == [(CHAT, TEXT, {"reply_to": None, "parse_mode": None,
                                                     "link_preview": False})]
        action, = apps.actions
        assert action.actor == duet.ACTOR and not action.as_owner
        assert action.facts.live_send and action.facts.trust_class == "agent"
        assert (await duet_pending.get(shown["pending_id"])).text is None
        records = await audit_rows()
        assert [r.tool for r in records] == ["chats", "chats", "history", "history", "search", "search",
                                             "prepare", "status", "send", "status"]
        for row in records:
            assert row.client == duet.ACTOR and row.created_at and row.before is None
            assert TEXT not in json.dumps(row.args)
            assert row.status == ("sent" if row.tool == "send" else "done")
            assert row.args == ({"pending": shown["pending_id"]} if row.tool == "send" else {})
            assert row.after == ({"message_id": 42} if row.tool == "send" else None)


async def test_private_boundary_validates_permissions_before_touching_account(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        read = (await connect(apps.public, apps.client_id, scopes=[duet.READ]))["access_token"]
        search = (await connect(apps.public, apps.client_id, scopes=[duet.SEARCH]))["access_token"]
        for headers in [{}, {"X-Internal-Secret": "test-duet-internal-only"}, bearer("m" * 40)]:
            assert (await apps.private.post("/duet/chats", json={}, headers=headers)).status_code == 401
        for token, operation, args in [(read, "search", {"query": QUERY}), (search, "history", {"chat_id": CHAT}),
                                        (read, "prepare", {"chat_id": CHAT, "text": TEXT}),
                                        (read, "status", {"pending_id": "0" * 32})]:
            assert (await apps.private.post("/duet/" + operation, json=args, headers=bearer(token))).status_code == 403
        assert (await apps.private.post("/duet/chats", json={"as_owner": True}, headers=bearer(read))).status_code == 422
        assert (await revoke(apps.public, apps.client_id, read)).status_code == 200
        assert (await apps.private.post("/duet/chats", json={}, headers=bearer(read))).status_code == 401
        assert apps.telegram.account_checks == 0 and not apps.telegram.sends


async def test_search_continuations_over_mcp_and_revocation(monkeypatch, sqlite_db):
    monkeypatch.setattr(duet_pages, "_STEPS", 1)
    async with in_process_apps(monkeypatch) as apps:
        token = (await connect(apps.public, apps.client_id))["access_token"]
        first = await invoke(apps, token, "chats", query="private")
        assert first["partial"] and first["dialogs"] == [] and first["next_cursor"]
        tail = await invoke(apps, token, "chats", query="private", cursor=first["next_cursor"])
        assert tail["dialogs"] == [{"chat_id": CHAT, "title": "Private title"}]
        replay = await invoke(apps, token, "chats", query="private", cursor=first["next_cursor"])
        assert replay["status"] == "restart" and not replay["dialogs"]
        search = await invoke(apps, token, "search", query=QUERY)
        for _ in range(4):
            assert search["partial"] and not search["messages"]
            search = await invoke(apps, token, "search", query=QUERY, cursor=search["next_cursor"])
        assert [m["id"] for m in search["messages"]] == [5]
        args = {"query": QUERY, "cursor": search["next_cursor"]}
        apps.telegram.owner = 0
        denied = await apps.private.post("/duet/search", json=args, headers=bearer(token))
        assert denied.status_code == 403 and TEXT not in denied.text
        apps.telegram.owner = 123456
        await revoke(apps.public, apps.client_id, token)
        denied = await apps.private.post("/duet/search", json=args, headers=bearer(token))
        assert denied.status_code == 401 and TEXT not in denied.text
        assert all(row.args == {} for row in await audit_rows())


async def test_existing_dialog_correct_owner_and_guard_required(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        for op, args in [("history", {}), ("search", {"query": QUERY}), ("prepare", {"text": TEXT})]:
            response = await apps.private.post("/duet/" + op, json={**args, "chat_id": FOREIGN}, headers=headers)
            assert response.status_code == 404
        apps.telegram.owner = 12
        response = await apps.private.post("/duet/prepare", json={"chat_id": CHAT, "text": TEXT},
                                           headers=headers)
        assert response.status_code == 403
        apps.telegram.owner = 123456
        pending_id = await prepared(apps, headers)
        await owner_approves(pending_id)

        async def block(action):
            return Decision(allowed=False)

        monkeypatch.setattr(duet_dialogs, "check_action", block)
        assert (await execute(apps, pending_id)).status_code == 403
        assert (await duet_pending.get(pending_id)).status == "failed"
        assert not apps.telegram.sends


async def test_read_drops_results_when_revoked_in_flight(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        tokens = await connect(apps.public, apps.client_id)
        original = apps.telegram.iter_messages

        async def revoke_during_history(peer, **kwargs):
            assert (await revoke(apps.public, apps.client_id, tokens["refresh_token"])).status_code == 200
            async for message in original(peer, **kwargs):
                yield message

        monkeypatch.setattr(apps.telegram, "iter_messages", revoke_during_history)
        result = await apps.private.post("/duet/history", json={"chat_id": CHAT},
                                         headers=bearer(tokens["access_token"]))
        assert result.status_code == 401 and TEXT not in result.text


async def test_concurrent_executes_send_once_and_prepare_is_rate_limited(monkeypatch, sqlite_db):
    async with in_process_apps(monkeypatch) as apps:
        headers = bearer((await connect(apps.public, apps.client_id))["access_token"])
        pending_id = await prepared(apps, headers)
        await owner_approves(pending_id)
        responses = await asyncio.gather(*(execute(apps, pending_id) for _ in range(2)))
        assert sorted(r.status_code for r in responses) == [200, 409]
        monkeypatch.setattr(duet_usage, "SEND_PER_MINUTE", 1)
        response = await apps.private.post("/duet/prepare", json={"chat_id": CHAT, "text": TEXT},
                                           headers=headers)
        assert response.status_code == 429
        monkeypatch.setattr(duet_usage, "READ_PER_MINUTE", 1)
        assert (await apps.private.post("/duet/chats", json={}, headers=headers)).status_code == 200
        assert (await apps.private.post("/duet/search", json={"query": QUERY}, headers=headers)).status_code == 429
        assert len(apps.telegram.sends) == 1


async def test_indeterminate_send_does_not_retry_or_log_content(monkeypatch, sqlite_db, caplog):
    async with in_process_apps(monkeypatch) as apps:
        pending_id = await prepared(apps, bearer((await connect(apps.public, apps.client_id))["access_token"]))
        await owner_approves(pending_id)
        apps.telegram.fail_send = True
        failed = await execute(apps, pending_id)
        assert failed.status_code == 502
        assert (await execute(apps, pending_id)).status_code == 409
        assert len(apps.telegram.sends) == 1
        item = await duet_pending.get(pending_id)
        assert item.status == "unknown" and item.text is None
        row = next(r for r in await audit_rows() if r.tool == "send")
        assert row.args == {"pending": pending_id} and row.status == "unknown" and row.after is None
        assert TEXT not in failed.text and TEXT not in caplog.text
