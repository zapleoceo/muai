"""Токен комнаты видит только room_*-инструменты, токен владельца — только память."""
from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest
from room_kit import ROUTING
from room_rpc_kit import enrolled_instance
from vera_mcp.auth import (
    WeakTokenError,
    allowed_rooms,
    load_room_tokens,
    validate_room_tokens,
)
from vera_mcp.server import build_app

OWNER_TOKEN = "".join(('owner-to', 'ken-0123', '456789-0', '12345678', '9'))
ROOM_CLAUDE = "room-claude-0123456789-0123456789"
ROOM_CODEX = "room-codex-abcdefghij-abcdefghij"
HEADERS = {"Accept": "application/json, text/event-stream",
           "Content-Type": "application/json"}


def _rpc(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def _auth(token: str) -> dict:
    return {**HEADERS, "Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _open_client():
    app = build_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


@pytest.fixture
def room_client(monkeypatch, sqlite_db):
    monkeypatch.setenv("MCP_TOKENS", f"claude:{OWNER_TOKEN}")
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE},codex:{ROOM_CODEX}")
    return _open_client


async def _tool_names(c: httpx.AsyncClient, token: str) -> set[str]:
    r = await c.post("/mcp", json=_rpc("tools/list"), headers=_auth(token))
    assert r.status_code == 200
    return {t["name"] for t in r.json()["result"]["tools"]}


@pytest.mark.asyncio
async def test_existing_message_reader_injects_actual_actor_for_private_files(room_client):
    import base64
    import hashlib

    from vera_shared.office import images, intake
    from vera_shared.office.acl import OfficePrincipal
    from vera_shared.room import messages, tasks

    content = b"Office file proof HTTP-20261105\n"
    principal = OfficePrincipal(name="vbot", project="Veranda")
    made = await intake.create_task(principal, "file-http", "File", "Test only",
        {"channel": "test"}, {"channel": "test"}, attachments=[{
            "type": "document", "file_id": "test", "mime": "text/plain",
            "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}])
    await images.put_image(principal, made["task_id"], 0, content)
    msg = (await messages.history(room="main", task_id=made["task_id"], limit=10))[0]
    await tasks.claim(room="main", task_id=made["task_id"], agent="claude", lease_seconds=300)
    async with room_client() as c:
        claude = await enrolled_instance(c, ROOM_CLAUDE)
        codex = await enrolled_instance(c, ROOM_CODEX)
        params = {"name": "room_message_get", "arguments": {"id": msg["id"], "instance": claude}}
        response = await c.post("/mcp", json=_rpc("tools/call", params),
                                headers=_auth(ROOM_CLAUDE))
        result = response.json()["result"]
        assert result.get("isError") is not True, result
        assert result["structuredContent"]["attachments"][0]["content"].encode() == content
        params["arguments"]["instance"] = codex
        other = await c.post("/mcp", json=_rpc("tools/call", params),
                            headers=_auth(ROOM_CODEX))
        view = other.json()["result"]["structuredContent"]
        assert "required" not in view and "attachments" not in view
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP8zwAC"
            "TGCSAQANHQEDgslx/wAAAABJRU5ErkJggg==")
        image_task = await intake.create_task(principal, "image-existing-http", "Image", "Test",
            {"channel": "test"}, {"channel": "test"}, attachments=[{
                "type": "photo", "file_id": "test-image", "mime": "image/png",
                "size": len(png), "sha256": hashlib.sha256(png).hexdigest()}])
        await images.put_image(principal, image_task["task_id"], 0, png)
        image_message = (await messages.history(
            room="main", task_id=image_task["task_id"], limit=10))[0]
        await tasks.claim(room="main", task_id=image_task["task_id"], agent="claude",
                          lease_seconds=300)
        response = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_message_get", "arguments": {"id": image_message["id"], "instance": claude}}),
            headers=_auth(ROOM_CLAUDE))
        result = response.json()["result"]
        assert result.get("isError") is not True, result
        picture = next(item for item in result["content"] if item["type"] == "image")
        assert base64.b64decode(picture["data"]) == png
        assert result["structuredContent"]["attachments"][0]["encoding"] == "mcp-image"
        binary = b"PK\x03\x04synthetic opaque file\x00" + b"x" * (1024 * 1024)
        file_task = await intake.create_task(principal, "opaque-http", "Opaque file", "Test",
            {"channel": "test"}, {"channel": "test"}, attachments=[{
                "type": "document", "file_id": "opaque", "mime": "application/zip",
                "size": len(binary), "sha256": hashlib.sha256(binary).hexdigest()}])
        await images.put_image(principal, file_task["task_id"], 0, binary)
        file_message = (await messages.history(
            room="main", task_id=file_task["task_id"], limit=10))[0]
        await tasks.claim(room="main", task_id=file_task["task_id"], agent="claude",
                          lease_seconds=300)
        response = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_message_get", "arguments": {"id": file_message["id"], "instance": claude}}),
            headers=_auth(ROOM_CLAUDE))
        result = response.json()["result"]
        assert result.get("isError") is not True, result
        resource = next(item["resource"] for item in result["content"]
                        if item["type"] == "resource")
        assert resource["mimeType"] == "application/octet-stream"
        assert base64.b64decode(resource["blob"]) == binary
        assert result["structuredContent"]["attachments"][0]["encoding"] == "mcp-resource"


def test_room_tokens_parse_and_drop_short():
    assert load_room_tokens({"ROOM_TOKENS": f"codex:{ROOM_CODEX},x:short"}) == {
        ROOM_CODEX: "codex"}


def test_room_token_must_not_reuse_an_owner_token():
    with pytest.raises(ValueError, match="reuse an MCP token"):
        validate_room_tokens({"MCP_TOKENS": f"claude:{OWNER_TOKEN}",
                              "ROOM_TOKENS": f"claude:{OWNER_TOKEN}"})


def test_same_room_token_under_two_names_refuses_start():
    with pytest.raises(ValueError, match="same token twice"):
        validate_room_tokens({"ROOM_TOKENS": f"claude:{ROOM_CODEX},codex:{ROOM_CODEX}"})


def test_allowed_rooms_default_to_main():
    assert allowed_rooms({}) == {"main"}
    assert allowed_rooms({"ROOM_NAMES": "main, proj-a ,"}) == {"main", "proj-a"}


def test_short_room_token_refuses_start():
    with pytest.raises(WeakTokenError, match="ROOM tokens for codex"):
        validate_room_tokens({"ROOM_TOKENS": "codex:short"})


@pytest.mark.asyncio
async def test_room_token_sees_only_room_tools(room_client):
    async with room_client() as c:
        names = await _tool_names(c, ROOM_CODEX)
    assert names == {"room_post", "room_inbox", "room_ack", "room_history",
                     "room_message_get", "room_inbox_event", "room_whatsapp", "room_zalo",
                     "room_task_personal", "room_task_open",
                     "room_task_claim", "room_task_update", "room_task_progress",
                     "room_task_state", "room_task_history", "room_task_wait",
                     "room_task_qa_submit", "room_task_outgoing",
                     "room_task_next", "room_task_release", "room_tasks", "room_task_ask",
                     "room_task_answer_ack", "room_task_questions", "room_task_handoff",
                     "room_task_handoff_accept", "room_task_handoff_decline",
                     "room_task_attest", "room_task_attested_complete",
                     "room_task_cancel", "room_task_inventory", "room_task_image",
                     "room_task_changes", "room_family_add",
                     "room_inbox_wait", "room_closure_notice", "room_task_intake",
                     "room_instance_hello", "room_executor_register", "room_executor_report", "room_rules_ack", "office_guard_check",
                     "hello", "inbox", "post", "event_get", "task_open", "task_next", "task_claim", "task_get",
                     "task_list", "task_update", "task_finish", "ask_owner", "machine_sessions"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "chats", "history"])
async def test_room_zalo_refuses_developer_before_reading(room_client, monkeypatch, action):
    from vera_mcp import zalo_send
    from vera_shared.events import zalo

    async def no_read(*args, **kwargs):
        pytest.fail("A developer must not reach personal Zalo data")

    monkeypatch.setattr(zalo_send, "receiver_status", no_read)
    monkeypatch.setattr(zalo, "chats", no_read)
    monkeypatch.setattr(zalo, "history", no_read)
    async with room_client() as c:
        instance = await enrolled_instance(c, ROOM_CODEX)
        response = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_zalo", "arguments": {"action": action, "instance": instance},
        }), headers=_auth(ROOM_CODEX))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    assert "not_allowed" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_changes_access_and_transport(room_client):
    async with room_client() as c:
        assert "room_task_changes" not in await _tool_names(c, OWNER_TOKEN)
        instance = await enrolled_instance(c, ROOM_CODEX)
        params = {"name": "room_task_changes", "arguments": {"after_id": 0, "instance": instance}}
        response = await c.post("/mcp", json=_rpc("tools/call", params),
                                headers=_auth(ROOM_CODEX))
        assert response.json()["result"]["structuredContent"]["changes"] == []


@pytest.mark.asyncio
async def test_metadata_tool_registered_only_with_activation_flag(room_client, monkeypatch):
    monkeypatch.setenv("ROOM_METADATA_ENABLED", "1")
    async with room_client() as c:
        room_names = await _tool_names(c, ROOM_CODEX)
        office_names = await _tool_names(c, OWNER_TOKEN)
    assert "room_task_metadata_correct" in room_names
    assert "room_task_metadata_correct" not in office_names


@pytest.mark.asyncio
async def test_office_executor_tools_registered_only_with_activation_flag(room_client,
                                                                          monkeypatch):
    executor_tools = {"office_hello", "office_report", "office_wait", "office_probe_result",
                      "office_state"}
    async with room_client() as c:
        assert not executor_tools & await _tool_names(c, ROOM_CODEX)
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "claude")
    async with room_client() as c:
        room_names = await _tool_names(c, ROOM_CODEX)
        owner_names = await _tool_names(c, OWNER_TOKEN)
    assert executor_tools <= room_names
    assert not executor_tools & owner_names


@pytest.mark.asyncio
async def test_owner_token_does_not_get_room_tools(room_client):
    async with room_client() as c:
        names = await _tool_names(c, OWNER_TOKEN)
    assert "sql_query" in names and not any(n.startswith("room_") for n in names)


@pytest.mark.asyncio
async def test_room_token_cannot_call_memory_tools(room_client):
    async with room_client() as c:
        r = await c.post("/mcp", json=_rpc(
            "tools/call", {"name": "sql_query", "arguments": {"query": "select 1"}}),
            headers=_auth(ROOM_CODEX))
    assert r.json()["result"]["isError"] is True


@pytest.mark.asyncio
async def test_message_round_trip_between_agents_over_http(room_client):
    async with room_client() as c:
        claude = await enrolled_instance(c, ROOM_CLAUDE)
        codex = await enrolled_instance(c, ROOM_CODEX)
        args = {"instance": claude, "body": "привет", "to": "codex", "status": "request"}
        rejected = await c.post("/mcp", json=_rpc(
            "tools/call", {"name": "room_post", "arguments": args}),
            headers=_auth(ROOM_CLAUDE))
        assert rejected.json()["result"]["isError"] is True
        assert "task_required" in rejected.text
        minimal = {"instance": claude, "task_id": "hello-task", "title": "Greeting"}
        incomplete = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_task_open", "arguments": minimal}), headers=_auth(ROOM_CLAUDE))
        assert incomplete.json()["result"]["isError"] is True
        assert all(key in incomplete.text for key in ("task_incomplete", "project", "responsible", "next_action"))
        direct = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_post", "arguments": {"instance": claude, "to": "codex", "body": "Нарисуй портрет"}}),
            headers=_auth(ROOM_CLAUDE))
        assert direct.json()["result"]["isError"] is True and "task_required" in direct.text
        opened = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_task_open", "arguments": minimal | ROUTING}),
            headers=_auth(ROOM_CLAUDE))
        assert opened.json()["result"]["structuredContent"]["created"] is True
        r = await c.post("/mcp", json=_rpc("tools/call", {
            "name": "room_post", "arguments": args | {"task_id": "hello-task"}}),
            headers=_auth(ROOM_CLAUDE))
        assert not r.json()["result"].get("isError")
        r = await c.post("/mcp", json=_rpc(
            "tools/call", {"name": "room_inbox", "arguments": {"instance": codex}}),
            headers=_auth(ROOM_CODEX))
    (msg,) = r.json()["result"]["structuredContent"]["messages"]
    assert (msg["from"], msg["to"], msg["body"]) == ("claude", "codex", "привет")
    assert msg["task_id"] == "hello-task"


@pytest.mark.asyncio
async def test_healthz_still_open(room_client):
    async with room_client() as c:
        assert (await c.get("/healthz")).status_code == 200


@pytest.mark.asyncio
async def test_repeated_handoff_uses_addressed_message_id(room_client):
    async with room_client() as c:
        actors = {token: await enrolled_instance(c, token) for token in (ROOM_CLAUDE, ROOM_CODEX)}

        async def call(token, name, **params):
            params["instance"] = actors[token]
            method = {"name": name, "arguments": params}
            response = await c.post("/mcp", json=_rpc("tools/call", method), headers=_auth(token))
            assert response.status_code == 200
            return response.json()["result"]

        tid = "mcp-handoff"
        claim = await call(ROOM_CLAUDE, "room_task_claim", task_id=tid)
        fence = claim["structuredContent"]["task"]["fencing_token"]
        for attempt in range(2):
            hand = await call(ROOM_CLAUDE, "room_task_handoff", task_id=tid, fencing_token=fence,
                              to="codex", estimate_hours="1,5" if attempt else 3)
            assert hand["structuredContent"]["task"]["offered_estimate_hours"] == (1.5 if attempt else 3)
            ident = hand["structuredContent"]["task"]["offer_id"]
            if not attempt:
                declined = await call(ROOM_CODEX, "room_task_handoff_decline", task_id=tid, offer_id=ident)
                assert declined["structuredContent"]["ok"]
                old = ident
        inbox = (await call(ROOM_CODEX, "room_inbox"))["structuredContent"]["messages"]
        assert inbox[-1]["message_id"] == ident and inbox[-1]["to"] == "codex"
        stale = await call(ROOM_CODEX, "room_task_handoff_accept", task_id=tid, offer_id=old)
        assert stale["isError"]
        reply = await call(ROOM_CODEX, "room_task_handoff_accept", task_id=tid, offer_id=ident)
        assert reply["structuredContent"]["task"]["offer_id"] == ident
        assert reply["structuredContent"]["task"]["estimate_hours"] == 1.5
        out = (await call(ROOM_CLAUDE, "room_inbox"))["structuredContent"]["messages"]
        assert [m["in_reply_to"] for m in out if m["status"] == "info" and m["message_id"].startswith("accepted-")] == [ident]

@pytest.mark.asyncio
async def test_the_former_reviewer_token_opens_nothing(room_client, monkeypatch):
    token = "".join(('review-w', 'orker-on', 'ly-01234', '56789abc', 'def'))
    monkeypatch.setenv("ROOM_TOKENS", f"office-qa:{token},codex:{ROOM_CODEX}")
    async with room_client() as c:
        refused = await c.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={})
        assert refused.status_code == 403
        assert "room_task_qa_submit" in await _tool_names(c, ROOM_CODEX)


async def _call(c: httpx.AsyncClient, token: str, name: str, **arguments) -> dict:
    r = await c.post("/mcp", json=_rpc("tools/call", {"name": name, "arguments": arguments}),
                     headers=_auth(token))
    assert r.status_code == 200
    return r.json()["result"]


@pytest.mark.asyncio
async def test_room_refusals_tell_the_agent_why(room_client, monkeypatch):
    from vera_shared.room import tasks

    async with room_client() as c:
        holder, other = (await enrolled_instance(c, ROOM_CLAUDE),
                         await enrolled_instance(c, ROOM_CODEX))
        await _call(c, ROOM_CLAUDE, "room_task_open", task_id="BUSY-1", title="x", instance=holder,
                    **ROUTING)
        held = await _call(c, ROOM_CLAUDE, "room_task_claim", task_id="BUSY-1", instance=holder)
        assert held["structuredContent"]["ok"], held
        busy = await _call(c, ROOM_CODEX, "room_task_claim", task_id="BUSY-1", instance=other)
        assert busy["isError"]
        assert "task_busy: held: task 'BUSY-1' is held by claude" in busy["content"][0]["text"]
        stale = await _call(c, ROOM_CLAUDE, "room_task_progress", task_id="BUSY-1",
                            fencing_token=99, result="x", instance=holder)
        assert "stale_lease: " in stale["content"][0]["text"]
        old = await _call(c, ROOM_CLAUDE, "room_task_claim", task_id="BUSY-1", instance="li_no~no")
        assert "stale_instance: " in old["content"][0]["text"]

        async def broken(**_):
            raise RuntimeError("private detail")

        monkeypatch.setattr(tasks, "claim", broken)
        hidden = await _call(c, ROOM_CLAUDE, "room_task_claim", task_id="BUSY-1", instance=holder)
        assert hidden["isError"] and "private detail" not in hidden["content"][0]["text"]


@pytest.mark.asyncio
async def test_invalid_refs_and_depends_on_name_the_rule_without_echo(room_client):
    from vera_shared.room.task_refs import MAX_EXCERPT_LEN

    good = {"kind": "url", "ref": "x"}
    refs = (([{"kind": "github", "ref": "private-x"}], "refs[0].kind: ref kind must be one of"),
            ([{**good, "private-x": "t"}], "refs[0]: ref must be an object with kind, ref, excerpt only"),
            ([good, {"kind": "url", "ref": ""}], "refs[1].ref: ref must be a string of 1..500 chars"),
            ([{**good, "excerpt": "private-x" * (MAX_EXCERPT_LEN // 9 + 1)}], "refs[0].excerpt: excerpt must be a string"),
            ([good, "private-x"], "refs[1]: ref must be an object"),
            ("private-x", "refs: refs must be a list of at most 20 items"),
            ([{"kind": "url", "ref": "private-x"}] * 21, "refs: refs must be a list of at most 20 items"))
    async with room_client() as c:
        me = await enrolled_instance(c, ROOM_CLAUDE)
        tools = {"room_task_open": ROUTING, "room_task_update": {"fencing_token": 1},
                 "room_task_ask": {"fencing_token": 1, "question": "?"},
                 "task_open": {"title": "x", **ROUTING}, "task_update": {"fencing_token": 1},
                 "ask_owner": {"fencing_token": 1, "question": "?"}}
        for name, extra in tools.items():
            for bad, why in refs:
                refused = await _call(c, ROOM_CLAUDE, name, task_id="REFS-1", instance=me,
                                      refs=bad, **extra)
                text = refused["content"][0]["text"]
                assert refused["isError"] and "invalid_refs: " in text and why in text, (name, text)
                assert "Allowed refs: [{kind: jira|url|event|chunk" in text, (name, text)
                assert "private-x" not in text
        for name in ("room_task_open", "room_task_update"):
            for deps, why in ((["private-x", "private-x"], "must not contain duplicates"),
                              (["DEPS-1"], "a task cannot depend on itself")):
                refused = await _call(c, ROOM_CLAUDE, name, task_id="DEPS-1", instance=me,
                                      depends_on=deps, **tools[name])
                text = refused["content"][0]["text"]
                assert refused["isError"] and "invalid_depends_on: " in text and why in text
                assert "private-x" not in text
