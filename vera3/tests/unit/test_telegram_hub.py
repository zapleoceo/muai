"""H1: the hub reaches the owner's Telegram for Duet and DOT only, never sends directly."""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from ingestor_telegram import duet_dialogs, duet_direct
from ingestor_telegram.duet_http import router
from sqlalchemy import func, select, update
from telegram_duet_support import MCP_HEADERS, register, synthetic_app
from telegram_duet_support import SECRET as INTERNAL
from test_telegram_duet_userbot import CHAT, TEXT, TelegramDouble
from test_telegram_duet_userbot import SECRET as APPROVAL
from vera_mcp import telegram_hub_tools
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_pending, duet_usage
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.office.policy.action import Decision

pytestmark = pytest.mark.asyncio
HUB_TOKEN = "h" * 40
PATH = duet.HUB_PATH
REQ = "req-0001-abcdef"


def headers(agent="dot", token=HUB_TOKEN):
    out = {**MCP_HEADERS, "Authorization": "Bearer " + token}
    if agent:
        out["X-Vera-Hub-Agent"] = agent
    return out


async def add_agent(name, allow=("*",), enabled=True):
    async with get_session() as db:
        if await db.scalar(select(func.count(HubUpstreamRow.id))) == 0:
            db.add(HubUpstreamRow(project="personal", slug="telegram", title="tg", transport="http",
                                  url="http://mcp:8000" + duet.HUB_PATH, auth_kind="bearer",
                                  enabled=True))
        db.add(HubAgentRow(name=name, token_hash=name.ljust(64, "0"), token_prefix="t",
                           allow=list(allow), enabled=enabled))


@asynccontextmanager
async def apps(monkeypatch):
    async with synthetic_app(monkeypatch) as public:
        monkeypatch.setenv("ROOM_TOKENS", "other:" + "r" * 40 + ",hub:" + HUB_TOKEN)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", await register(public))
        monkeypatch.setenv("DUET_APPROVAL_SECRET", APPROVAL)
        telegram = TelegramDouble()
        private_app = FastAPI()
        private_app.include_router(duet_direct.router(telegram))
        private_app.include_router(router(telegram))
        transport = httpx.ASGITransport(app=private_app)

        def local_userbot():
            return httpx.AsyncClient(transport=transport, base_url="http://test-userbot")

        async def allow(action):
            return Decision(allowed=True)

        monkeypatch.setattr(telegram_hub_tools, "userbot_client", local_userbot)
        monkeypatch.setattr(duet_dialogs, "check_action", allow)
        async with local_userbot() as private:
            yield SimpleNamespace(public=public, private=private, telegram=telegram)


async def rpc(a, method="tools/list", agent="dot", token=HUB_TOKEN, **params):
    return await a.public.post(PATH, headers=headers(agent, token),
                               json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


async def call(a, name, agent="dot", **args):
    return await rpc(a, "tools/call", agent, name=name, arguments=args)


def payload(response):
    result = response.json()["result"]
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


async def test_only_the_seven_tools_and_only_for_duet_and_dot(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        for name in ("dot", "claude-duet", "other"):
            await add_agent(name)
        for agent in ("dot", "claude-duet"):
            listed = (await rpc(a, agent=agent)).json()["result"]["tools"]
            assert sorted(t["name"] for t in listed) == sorted(telegram_hub_tools.TOOLS)
        prepare = next(t for t in listed if t["name"] == "telegram_send_prepare")
        assert "request_id" in prepare["inputSchema"]["required"]
        assert (await rpc(a, agent="other")).status_code == 403
        # the hub names no agent on initialize and tools/list: they work, calls do not
        assert (await rpc(a, agent=None)).status_code == 200
        for agent in (None, "hub"):
            denied = (await call(a, "telegram_chats", agent=agent)).json()["result"]
            assert denied["isError"] is True and not a.telegram.account_checks
        assert (await rpc(a, token="x" * 40)).status_code == 401
        assert (await rpc(a, token="r" * 40)).status_code == 401, "a room token is not the hub's"
        assert (await call(a, "telegram_chats", agent="other")).status_code == 403
        assert payload(await call(a, "telegram_chats", limit=1))["dialogs"][0]["chat_id"] == 11


async def test_private_path_refuses_everyone_but_the_mcp_service(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        for extra in ({}, {"X-Internal-Secret": "wrong"}):
            assert (await a.private.post("/hub/chats", json={}, headers={
                **extra, "X-Vera-Hub-Agent": "dot"})).status_code == 401
        ok = {"X-Internal-Secret": INTERNAL}
        for agent in ("other", ""):
            assert (await a.private.post("/hub/chats", json={}, headers={
                **ok, "X-Vera-Hub-Agent": agent})).status_code == 403
        assert a.telegram.account_checks == 0, "refused before touching the account"
        assert (await a.private.post("/hub/chats", json={}, headers={
            **ok, "X-Vera-Hub-Agent": "dot"})).status_code == 200
        assert a.telegram.account_checks > 0


async def test_no_direct_send_and_no_rules(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        for name in ("telegram_send", "telegram_rule_set", "telegram_rules_list"):
            response = await call(a, name, chat_id=CHAT, text=TEXT, request_id=REQ)
            assert response.json()["result"]["isError"] is True
        ok = {"X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": "dot"}
        direct = {"chat_id": CHAT, "text": TEXT, "request_id": REQ}
        assert (await a.private.post("/hub/send_direct", json=direct, headers=ok)).status_code == 422
        assert (await a.private.post("/duet/send_direct", json=direct, headers=ok)).status_code == 401
        assert not a.telegram.sends


async def test_repeated_request_id_adds_nothing(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        args = {"chat_id": CHAT, "text": TEXT, "request_id": REQ}
        first = payload(await call(a, "telegram_send_prepare", **args))
        again = payload(await call(a, "telegram_send_prepare", **args))
        assert first["status"] == "pending" and again["pending_id"] == first["pending_id"]
        async with get_session() as db:
            assert await db.scalar(select(func.count(DuetPendingSend.id))) == 1
        other = (await call(a, "telegram_send_prepare", **{**args, "text": "another"})).json()["result"]
        assert other["isError"] and "request_id_reused" in other["content"][0]["text"]
        elsewhere = payload(await call(a, "telegram_send_prepare", agent="dot",
                                       **{**args, "request_id": "req-0002-abcdef"}))
        assert elsewhere["pending_id"] != first["pending_id"]
        assert not a.telegram.sends, "prepare never sends"
        # a different agent with the same request_id is a different request
        await add_agent("claude-duet")
        mine = payload(await call(a, "telegram_send_prepare", agent="claude-duet", **args))
        assert mine["pending_id"] != first["pending_id"]


async def test_revoking_hub_rights_acts_on_the_next_call_and_voids_pending(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        pending_id = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                        request_id=REQ))["pending_id"]
        await duet_pending.announced(pending_id, 777)

        async def set_hub(**values):
            async with get_session() as db:
                await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(**values))

        await set_hub(allow=["vera"])  # allow list no longer covers personal/telegram
        assert (await call(a, "telegram_chats")).status_code == 403
        assert (await a.private.post("/hub/chats", json={}, headers={
            "X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": "dot"})).status_code == 401
        assert await duet_pending.decide(pending_id, 777, approve=True) == "revoked"
        await set_hub(allow=["*"], enabled=False)
        assert (await call(a, "telegram_chats")).status_code == 403
        await set_hub(enabled=True, allow=["personal/telegram"])
        assert payload(await call(a, "telegram_chats", limit=1))["dialogs"]
        assert not a.telegram.sends


async def set_row(**values):
    async with get_session() as db:
        await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "telegram").values(**values))


async def test_the_connector_row_is_the_real_switch(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        pending_id = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                        request_id=REQ))["pending_id"]
        await duet_pending.announced(pending_id, 777)
        for n, values in enumerate(({"enabled": False}, {"url": "http://mcp:8000/mcp"})):
            await set_row(**values)
            assert (await call(a, "telegram_chats")).status_code == 403
            assert (await a.private.post("/hub/chats", json={}, headers={
                "X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": "dot"})).status_code == 401
            assert await duet_pending.decide(pending_id, 777, approve=True) == "revoked"
            await set_row(enabled=True, url="http://mcp:8000" + duet.HUB_PATH)
            pending_id = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                            request_id=f"{REQ}-{n}"))["pending_id"]
            await duet_pending.announced(pending_id, 777)
        await set_row(enabled=False)
        await duet_pending.announced(pending_id, 777)
        assert await duet_pending.decide(pending_id, 777, approve=True) == "revoked"
        assert not a.telegram.sends


async def cycle_row():
    """Disable then re-enable the connector row. The database trigger (migration 109, proven in
    tests/integration/test_hub_access_generation_pg.py) bumps the generation on each change."""
    for enabled in (False, True):
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "telegram").values(
                enabled=enabled, access_generation=HubUpstreamRow.access_generation + 1))


async def test_disable_then_enable_does_not_revive_an_old_send(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        waiting = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                     request_id=REQ))["pending_id"]
        approved = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                      request_id=REQ + "-b"))["pending_id"]
        for n, pending_id in enumerate((waiting, approved)):
            await duet_pending.announced(pending_id, 700 + n)
        assert await duet_pending.decide(approved, 701, approve=True) == "approved"
        await cycle_row()  # off, then on again: the agent and the row look exactly as before
        assert (await call(a, "telegram_chats")).status_code == 200
        assert await duet_pending.decide(waiting, 700, approve=True) == "revoked"
        refused = await a.private.post("/duet/execute", json={"pending_id": approved},
                                       headers={"X-Duet-Approval": APPROVAL})
        assert refused.status_code == 409 and refused.json()["detail"] == "not_approved_or_revoked"
        assert not a.telegram.sends
        stale = payload(await call(a, "telegram_send_status", pending_id=approved))
        assert stale["status"] == "revoked"
        # a fresh prepare after the re-enable works, even with a reused request_id
        fresh = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT, request_id=REQ))
        assert fresh["pending_id"] not in (waiting, approved) and fresh["status"] == "pending"
        await duet_pending.announced(fresh["pending_id"], 710)
        assert await duet_pending.decide(fresh["pending_id"], 710, approve=True) == "approved"
        done = await a.private.post("/duet/execute", json={"pending_id": fresh["pending_id"]},
                                    headers={"X-Duet-Approval": APPROVAL})
        assert done.status_code == 200 and [s[1] for s in a.telegram.sends] == [TEXT]


async def test_regranting_an_agent_does_not_revive_its_old_sends(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        waiting = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                     request_id=REQ))["pending_id"]
        approved = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                      request_id=REQ + "-b"))["pending_id"]
        for n, pending_id in enumerate((waiting, approved)):
            await duet_pending.announced(pending_id, 800 + n)
        assert await duet_pending.decide(approved, 801, approve=True) == "approved"
        # revoke the agent and give the rights back; the trigger (migration 109) bumps the
        # agent's generation on each change of enabled or allow
        for values in ({"allow": ["vera"]}, {"allow": ["*"]}):
            async with get_session() as db:
                await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(
                    access_generation=HubAgentRow.access_generation + 1, **values))
        assert (await call(a, "telegram_chats")).status_code == 200, "the agent is back"
        assert await duet_pending.decide(waiting, 800, approve=True) == "revoked"
        refused = await a.private.post("/duet/execute", json={"pending_id": approved},
                                       headers={"X-Duet-Approval": APPROVAL})
        assert refused.status_code == 409 and not a.telegram.sends
        fresh = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT, request_id=REQ))
        await duet_pending.announced(fresh["pending_id"], 810)
        assert await duet_pending.decide(fresh["pending_id"], 810, approve=True) == "approved"
        assert (await a.private.post("/duet/execute", json={"pending_id": fresh["pending_id"]},
                                     headers={"X-Duet-Approval": APPROVAL})).status_code == 200


async def test_status_belongs_to_the_agent_that_prepared(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        await add_agent("claude-duet")
        pending_id = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                        request_id=REQ))["pending_id"]
        assert payload(await call(a, "telegram_send_status", pending_id=pending_id))["status"] == "pending"
        theirs = (await call(a, "telegram_send_status", agent="claude-duet",
                             pending_id=pending_id)).json()["result"]
        assert theirs["isError"] and "pending_not_found" in theirs["content"][0]["text"]


async def test_a_retry_costs_no_quota_and_never_touches_telegram(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        args = {"chat_id": CHAT, "text": TEXT, "request_id": REQ}
        first = payload(await call(a, "telegram_send_prepare", **args))
        checks = a.telegram.account_checks
        for _ in range(duet_usage.SEND_PER_MINUTE + 2):
            assert payload(await call(a, "telegram_send_prepare", **args))["pending_id"] == first["pending_id"]
        assert a.telegram.account_checks == checks
        async with get_session() as db:
            used = await db.scalar(select(func.count(McpAuditRow.id)).where(
                McpAuditRow.target_kind == "telegram_duet", McpAuditRow.tool == "prepare"))
        assert used == 1


async def test_hub_client_reaches_the_connector_end_to_end(monkeypatch, sqlite_db):
    """The real path: hub Registry/HttpUpstream/Catalog -> /mcp/telegram-hub -> /hub/{op} -> Telegram."""
    from vera_hub.catalog import Catalog
    from vera_hub.upstreams import Registry
    from vera_shared.hub.secrets import seal

    monkeypatch.setenv("HUB_SECRET_KEY", "k" * 64)
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "telegram").values(
                secret_enc=seal(HUB_TOKEN)))
            rows = list((await db.scalars(select(HubUpstreamRow))).all())

        async def loader():
            return rows

        registry = Registry(loader=loader, http=httpx.AsyncClient(
            transport=a.public._transport, base_url="http://mcp:8000"))
        up = (await registry.upstreams())[0]
        tools = await Catalog(registry).refresh(up)
        assert sorted(t["name"] for t in tools) == sorted(telegram_hub_tools.TOOLS)
        result = await registry.call(up, "tools/call", {"name": "telegram_chats",
                                                        "arguments": {"limit": 1}}, agent="dot")
        assert not result.get("isError") and result["structuredContent"]["dialogs"][0]["chat_id"] == 11
        refused = await registry.call(up, "tools/call", {"name": "telegram_chats", "arguments": {}})
        assert refused["isError"] is True
        await registry.close()


async def test_approved_hub_send_goes_out_only_after_owner_and_logs_stay_clean(
        monkeypatch, sqlite_db, caplog):
    caplog.set_level(logging.DEBUG)
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        pending_id = payload(await call(a, "telegram_send_prepare", chat_id=CHAT, text=TEXT,
                                        request_id=REQ))["pending_id"]
        assert not a.telegram.sends
        await duet_pending.announced(pending_id, 777)
        assert await duet_pending.decide(pending_id, 777, approve=True) == "approved"
        done = await a.private.post("/duet/execute", json={"pending_id": pending_id},
                                    headers={"X-Duet-Approval": APPROVAL})
        assert done.status_code == 200 and done.json()["message_id"] == 42
        assert [s[1] for s in a.telegram.sends] == [TEXT]
        status = payload(await call(a, "telegram_send_status", pending_id=pending_id))
        assert status["status"] == "sent"
        await call(a, "telegram_search", query="synthetic private search")
        async with get_session() as db:
            rows = (await db.scalars(select(McpAuditRow).where(
                McpAuditRow.target_kind == "telegram_duet"))).all()
        assert rows and all(TEXT not in json.dumps(r.args) for r in rows)
        assert {r.args.get("hub") for r in rows if r.tool == "prepare"} == {"dot"}
    for secret in (TEXT, INTERNAL, HUB_TOKEN, APPROVAL):
        assert secret not in caplog.text
