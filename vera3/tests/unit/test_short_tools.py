"""The twelve short Office tools over real MCP calls: same checks, short answers."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update
from vera_mcp import office_rules, tool_names
from vera_mcp.room_instructions import ROOM_INSTRUCTIONS
from vera_mcp.server import build_app
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import questions, session_forget, task_progress
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.passport_poll import touch
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
TOKENS = {"claude": "room-claude-0123456789-0123456789", "codex": "room-codex-abcdefghij-abcdefghij"}
SHORT = {"hello", "inbox", "post", "event_get", "task_open", "task_next", "task_claim", "task_get",
         "task_list", "task_update", "task_finish", "ask_owner"}
CARD = {"task_id": "short-1", "title": "Card", "project": "Vera", "responsible": "editor",
        "next_action": "Review the draft"}


class Office:
    def __init__(self, client):
        self.client = client

    async def rpc(self, actor, method, params):
        response = await self.client.post("/mcp", headers={
            "Authorization": f"Bearer {TOKENS[actor]}",
            "Accept": "application/json, text/event-stream",
        }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        assert response.status_code == 200
        return response.json()["result"]

    async def call(self, actor, tool, **arguments):
        result = await self.rpc(actor, "tools/call", {"name": tool, "arguments": arguments})
        assert not result.get("isError"), result
        return result["structuredContent"]

    async def refused(self, actor, tool, **arguments):
        result = await self.rpc(actor, "tools/call", {"name": tool, "arguments": arguments})
        assert result.get("isError"), result
        return result["content"][0]["text"]

    async def enter(self, actor, **arguments):
        return (await self.call(actor, "hello", model="fixture-1", **arguments))["instance"]


@pytest.fixture
def office(monkeypatch, sqlite_db):
    monkeypatch.setenv("MCP_TOKENS", "claude:owner-token-0123456789-0123456789")
    monkeypatch.setenv("ROOM_TOKENS", ",".join(f"{name}:{token}" for name, token in TOKENS.items()))

    @asynccontextmanager
    async def opened():
        app = build_app()
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                      base_url="http://t") as client):
            yield Office(client)
    return opened


async def test_catalog_is_short_and_old_names_point_to_the_new_ones(office):
    async with office() as o:
        listed = (await o.rpc("codex", "tools/list", {}))["tools"]
    tools = {tool["name"]: tool["description"] for tool in listed}
    assert set(tools) >= SHORT
    for name in SHORT:
        assert len(re.findall(r"[.!?](?:\s|$)", tools[name])) <= 2, name
    for old, new in tool_names.NEW_NAMES.items():
        assert new in SHORT and tools[old].endswith(f"Короткая замена: {new}.")
    assert "Короткая замена" not in tools["room_task_handoff"]
    assert len(ROOM_INSTRUCTIONS) < 1500
    assert all(f"{name}:" in ROOM_INSTRUCTIONS for name in SHORT)


async def test_the_query_for_old_names_covers_every_replaced_tool():
    path = Path(__file__).resolve().parents[2] / "scripts" / "office_old_tool_names.sql"
    named = re.findall(r"'(room_\w+)'", path.read_text(encoding="utf-8"))
    assert sorted(named) == sorted(tool_names.NEW_NAMES)


async def test_registration_is_required_and_the_refusal_is_short(office):
    async with office() as o:
        for tool, arguments in (("task_list", {}), ("task_next", {}), ("inbox", {}),
                                ("task_get", {"task_id": "short-1"})):
            refusal = await o.call("codex", tool, **arguments)
            assert refusal["ok"] is False and refusal["next"] == "hello"
            assert set(refusal) == {"ok", "reason", "next"}


async def test_messages_are_short_until_asked_in_full(office):
    async with office() as o:
        claude, codex = await o.enter("claude", session="Laptop"), await o.enter("codex")
        body = "word " * 100
        sent = await o.call("claude", "post", instance=claude, body=body, to="codex", message_id="m")
        again = await o.call("claude", "post", instance=claude, body=body, to="codex", message_id="m")
        assert again == {**sent, "repeated": True}
        page = await o.call("codex", "inbox", instance=codex)
        [message] = page["messages"]
        assert (message["id"], message["from"], message["cut"]) == (sent["id"], "Laptop", True)
        assert len(message["text"]) == 180 and "passport" not in page
        full = await o.call("codex", "inbox", instance=codex, message_id=sent["id"])
        assert full["message"]["body"] == body
        assert (await o.call("codex", "inbox", instance=codex, ack=sent["id"]))["messages"] == []
        waited = await o.call("codex", "inbox", instance=codex, wait_seconds=1)
        assert waited["ok"] and waited["messages"] == []
        text = await o.refused("claude", "post", instance=claude, body="do it", to="codex",
                               status="request")
        assert "task_required" in text and "через task_open" in text


async def test_a_card_goes_from_the_queue_to_done(office):
    async with office() as o:
        me = {"instance": await o.enter("claude", session="Laptop", computer="Acer")}
        opened = await o.call("claude", "task_open", **me, **CARD)
        line = "short-1 | Card | open | свободна | Review the draft"
        assert opened == {"ok": True, "created": True, "task": line}
        assert (await o.call("claude", "task_list", **me))["tasks"] == [line]
        assert (await o.call("claude", "task_list", **me, queue="all"))["tasks"] == [line]
        assert (await o.call("claude", "task_list", **me, queue="mine"))["tasks"] == []
        taken = await o.call("claude", "task_next", **me)
        held = {**me, "task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}
        assert taken["task"]["next_step"] == "Review the draft" and "note" not in taken["task"]
        assert " | Laptop | " in (await o.call("claude", "task_list", **me, queue="mine"))["tasks"][0]

        plain = await o.call("claude", "task_update", **held, progress="Read it")
        assert plain["ok"] and "remaining_hours" in plain["estimate"]
        assert (await o.call("claude", "task_update", **held, estimate_hours=2))["ok"]
        done = await o.call("claude", "task_update", **held, progress="Half", remaining_hours=1.5,
                            next_action="Finish", extend_seconds=3600)
        grown = await o.call("claude", "task_update", **held, remaining_hours=3, estimate_reason="More cases")
        assert grown["ok"] and "estimate" not in grown
        assert "estimate" not in done and done["lease_until"] > plain["lease_until"]
        waiting = await o.call("claude", "task_update", **held, wait_seconds=600, wait_reason="CI")
        assert waiting["waiting_until"]
        paused = await o.call("claude", "task_update", **held, state="review", note="Look at it")
        assert paused["ok"]

        log = await task_progress.history(room="main", task_id="short-1", since_id=None, limit=50)
        reports = [event for event in log if event["kind"] == "progress"]
        assert [(event["text"], event["data"].get("estimate_hours")) for event in reports] == [
            ("Read it", None), ("Half", 1.5)]
        assert "estimate_reason" not in reports[1]["data"]
        estimates = [event["data"] for event in log if event["kind"] == "metadata_updated"
                     and (event["data"] or {}).get("estimate_hours") is not None]
        assert [(item["estimate_hours"], item.get("estimate_reason")) for item in estimates] == [
            (2, None), (3, "More cases")]

        full = await o.call("claude", "task_get", **me, task_id="short-1", events=2)
        assert full["task"]["next_action"] == "Finish" and full["task"]["estimate_hours"] == 3
        assert [event["kind"] for event in full["events"]] == ["waiting", "review"]
        assert "questions" not in full
        vague = await o.refused("claude", "task_finish", **held, owner_result="Готово.")
        assert "что изменилось" in vague
        finished = await o.call("claude", "task_finish", **held, owner_result="Черновик проверен.", note="PR 1")
        assert finished == {"ok": True, "status": "done", "next": "task_next"}
        empty = await o.call("claude", "task_next", **me)
        assert empty["task"] is None and empty["next"].startswith("inbox") and empty["reason"]
        assert (await o.call("claude", "task_list", **me))["tasks"] == []
        assert len((await o.call("claude", "task_list", **me, status="done"))["tasks"]) == 1


async def test_only_the_holder_writes_and_half_filled_updates_are_refused(office):
    async with office() as o:
        claude, codex = await o.enter("claude"), await o.enter("codex")
        await o.call("claude", "task_open", instance=claude, **CARD)
        taken = await o.call("claude", "task_claim", instance=claude, task_id="short-1")
        held = {"task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}
        assert "task_busy" in await o.refused("codex", "task_claim", instance=codex, task_id="short-1")
        for who, handle, token in (("codex", codex, held["fencing_token"]), ("claude", claude, 99)):
            text = await o.refused(who, "task_update", instance=handle, task_id="short-1",
                                   fencing_token=token, progress="mine")
            assert "stale_lease" in text
        for arguments in ({}, {"wait_seconds": 60}, {"state": "paused"}, {"estimate_reason": "why"}):
            await o.refused("claude", "task_update", instance=claude, **held, **arguments)
        assert "task_not_found" in await o.refused("claude", "task_get", instance=claude, task_id="no")
        assert "not_allowed" in await o.refused("codex", "event_get", instance=codex, event_id=1)
        await o.refused("claude", "task_finish", instance=claude, **held, status="cancelled")
        dropped = await o.call("claude", "task_finish", instance=claude, **held, status="cancelled",
                               note="not needed")
        assert dropped["status"] == "cancelled"


async def test_a_question_to_the_owner_and_its_answer(office):
    async with office() as o:
        me = {"instance": await o.enter("claude")}
        await o.call("claude", "task_open", **me, **CARD)
        taken = await o.call("claude", "task_claim", **me, task_id="short-1")
        held = {**me, "task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}
        release = await o.call("claude", "ask_owner", **held, question="Можно смержить PR?")
        assert release["question"] is None and release["reason"]
        asked = await o.call("claude", "ask_owner", **held, question="Red or blue?")
        qid = asked["question"]["qid"]
        await questions.answer(room="main", task_id="short-1", qid=qid, text="Blue")
        listed = await o.call("claude", "ask_owner", **me, task_id="short-1")
        assert listed["questions"] == [
            {"qid": qid, "status": "answered", "question": "Red or blue?", "answers": ["Blue"]}]
        await o.refused("claude", "ask_owner", **me, task_id="short-1", ack_qid=qid)
        read = await o.call("claude", "ask_owner", **held, ack_qid=qid)
        assert read["question"]["status"] == "acked"


async def test_a_return_keeps_the_cards_and_skips_known_rules(office):
    async with office() as o:
        first = await o.call("claude", "hello", model="fixture-1", session="Laptop")
        assert first["rules"] == office_rules.TEXT and first["my_tasks"] == []
        old = first["instance"]
        await o.call("claude", "task_open", instance=old, **CARD)
        await o.call("claude", "task_claim", instance=old, task_id="short-1")
        back = await o.call("claude", "hello", model="fixture-1", session="Laptop", resume=old)
        assert "rules" not in back and back["next"].startswith("task_claim")
        assert back["my_tasks"][0].startswith("short-1 | ")
        text = await o.refused("claude", "task_list", instance=old)
        assert "stale_instance" in text and "вызови hello" in text and "room_" not in text
        again = await o.call("claude", "task_claim", instance=back["instance"], task_id="short-1")
        assert again["task"]["fencing_token"] > 1


async def test_new_rules_arrive_once_with_the_next_answer(office, monkeypatch):
    async with office() as o:
        me = {"instance": await o.enter("claude")}
        monkeypatch.setattr(office_rules, "VERSION", office_rules.VERSION + 1)
        told = await o.call("claude", "task_list", **me)
        assert told["rules"] == office_rules.TEXT and "required" not in told
        after = await o.call("claude", "task_list", **me)
        assert after == {"ok": True, "tasks": []}


@pytest.mark.parametrize(("tool", "arguments"), [
    ("room_task_claim", {"task_id": "short-1", "title": "Card"}), ("room_task_next", {}), ("room_tasks", {}),
    ("room_post", {"body": "Готово", "kind": "status", "to": "all"}), ("task_list", {})])
async def test_every_room_call_is_contact_and_a_forgotten_session_enters_again(office, sqlite_db, tool, arguments):
    async def seen():
        async with sqlite_db() as db:
            return await db.scalar(select(RoomLeaseInstanceRow.last_seen_at).where(
                RoomLeaseInstanceRow.principal == "codex"))

    async def silent(**ago):
        async with sqlite_db() as db:
            for model in (RoomLeaseInstanceRow, OfficeExecutorRow):
                await db.execute(update(model).where(model.principal == "codex").values(last_seen_at=utc_naive_now() - timedelta(**ago)))
            await db.commit()

    async with office() as o:
        instance = await o.enter("codex", session="Dev", label="Dev")
        await o.call("claude", "task_open", **{**CARD, "task_id": "fresh"},
                     instance=await o.enter("claude", session="Watch", label="Watch"))
        await silent(days=3)
        await o.rpc("codex", "tools/call", {"name": tool, "arguments": {
            **arguments, "instance": instance.split("~")[0] + "~foreign"}})
        assert await seen() < utc_naive_now() - timedelta(days=2)  # A dead handle is not contact.
        await o.call("codex", tool, **arguments, instance=instance)
        assert await seen() > utc_naive_now() - timedelta(minutes=1)
        assert await session_forget.forget_silent() == {}
        async with sqlite_db() as db:
            await db.execute(update(RoomTaskRow).values(lease_until=None))
            await db.commit()
        await silent(days=3)
        assert (await session_forget.forget_silent())["sessions"] == 1
        back = await o.call("codex", "hello", model="gpt-5.4", session="Dev", label="Dev", resume=instance)
        assert back["instance"].split("~")[0] != instance.split("~")[0] and back["rules"] == office_rules.TEXT


async def test_contact_is_written_at_most_once_a_minute(sqlite_db):
    issued = await register_instance(principal="codex", session="Dev")

    async def after(seconds, instance=issued["instance"]):
        before = utc_naive_now() - timedelta(seconds=seconds)
        async with sqlite_db() as db:
            await db.execute(update(RoomLeaseInstanceRow).values(last_seen_at=before))
            await db.commit()
        await touch("codex", instance)
        async with sqlite_db() as db:
            return await db.scalar(select(RoomLeaseInstanceRow.last_seen_at)) != before

    assert [await after(s) for s in (50, 70)] == [False, True]
    assert not await after(70, issued["instance_id"] + "~foreign")


@pytest.mark.parametrize("tool", ["hello", "room_executor_register"])
async def test_binding_only_for_delegated_room_registration(office, sqlite_db, monkeypatch, tool):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from vera_hub.auth import AgentCtx
    from vera_hub.rpc import HubRpc
    from vera_shared.db.models_hub import HubAgentRow
    from vera_shared.room.hub_pairing import verified_clients

    monkeypatch.setitem(TOKENS, "hub", "hub-test-123456789012345678901234")
    monkeypatch.setenv("ROOM_TOKENS", ",".join(f"{k}:{v}" for k, v in TOKENS.items()))
    async with sqlite_db() as db:
        db.add(HubAgentRow(id=17, name="codex", token_hash="fixture", allow=["vera"], access_generation=3))
        await db.commit()
    async with office() as o:
        o.client.headers["X-Vera-Hub-Agent"] = "codex"
        params = {"name": tool, "arguments": {"model": "fixture-1"}}
        direct = await o.rpc("codex", "tools/call", params)
        delegated = await o.rpc("hub", "tools/call", params)
    assert "hub_delegated" not in direct["structuredContent"]
    data = delegated["structuredContent"]
    assert data["hub_delegated"]["principal"] == "codex"
    key = data["instance"].split("~")[0]
    async with sqlite_db() as db:
        session = await db.get(RoomLeaseInstanceRow, key)
        eligible = {(key, session.epoch)}
    up = SimpleNamespace(project="vera", slug="room", id=1, url="http://mcp:8000/mcp",
                         transport="http", auth_kind="bearer", blocker=lambda: None)
    registry = SimpleNamespace(find=AsyncMock(return_value=up), call=AsyncMock())
    rpc = HubRpc(registry, None)
    monkeypatch.setattr(rpc, "_cached", AsyncMock(return_value=(None, False)))

    async def check(reply, generation=3, actor="codex"):
        registry.call.return_value = reply
        result = await rpc._call(AgentCtx(17, actor, ("vera",), access_generation=generation), 1,
                                 {"name": f"vera__room__{tool}", "arguments": {"hub_client_id": 18}})
        assert result["result"] == reply
        async with sqlite_db() as db:
            return await verified_clients(db, eligible)

    assert not await check({"structuredContent": {"instance": data["instance"], "ok": True}})
    for owner, epoch in (("codex", 0), ("claude", session.epoch)):
        bad = {**data, "hub_delegated": {"principal": owner, "epoch": epoch}}
        assert not await check({"structuredContent": bad})
    assert not await check(delegated, generation=2)
    assert not await check(delegated, actor="claude")
    up.url = "http://other/mcp"
    assert not await check(delegated)
    up.url = "http://mcp:8000/mcp"
    assert await check(delegated) == {(key, session.epoch): 17}
    async with sqlite_db() as db:
        assert (await db.get(HubAgentRow, 17)).allow == ["vera"]
        await db.execute(update(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.instance_id == key)
                         .values(principal="different"))
        assert not await verified_clients(db, eligible)
