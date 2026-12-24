"""The temporary openai/session measurement: it records sign-ins of `dot` and changes none of them."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select
from vera_mcp import session_probe
from vera_mcp.server import build_app
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

pytestmark = pytest.mark.asyncio

DOT = "room-dot-0123456789-0123456789-01"
CLAUDE = "room-claude-0123456789-0123456789"
CHAT = "v1/conversation-id-that-must-stay-out"
SALT = "unit-test-room-key-not-production-0123456789"


@pytest.fixture(autouse=True)
def _tokens(monkeypatch, sqlite_db):
    monkeypatch.setenv("MCP_TOKENS", "owner:owner-token-0123456789-0123456789")
    monkeypatch.setenv("ROOM_TOKENS", f"dot:{DOT},claude:{CLAUDE}")
    monkeypatch.setenv("ROOM_OAUTH_KEY", SALT)


async def _enter(tool: str = "hello", *, token: str = DOT, chat: str | None = CHAT,
                 agent: str = "openai-mcp/1.0.0", **arguments) -> dict:
    app = build_app()
    if tool != "room_instance_hello":
        arguments["model"] = "gpt-5"
    params = {"name": tool, "arguments": arguments, **({"_meta": {"openai/session": chat}} if chat else {})}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        answer = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                                   headers={"Authorization": f"Bearer {token}", "User-Agent": agent,
                                            "Accept": "application/json, text/event-stream"})
    return answer.json()["result"]


async def _records(sqlite_db) -> list[dict]:
    async with sqlite_db() as db:
        rows = await db.scalars(select(Item).where(Item.kind == session_probe.PROBE_KIND))
        return sorted((row.body for row in rows), key=lambda body: body["at"])


@pytest.mark.parametrize("tool", ["hello", "room_executor_register", "room_instance_hello"])
async def test_each_sign_in_is_recorded_once_without_the_raw_id(sqlite_db, caplog, tool):
    caplog.set_level(logging.DEBUG)
    result = await _enter(tool, session="DOT")
    assert not result.get("isError"), result
    (body,) = await _records(sqlite_db)
    assert (body["tool"], body["session"], body["outcome"], body["present"], body["codex"]) == (
        tool, "DOT", "ok", True, False)
    assert len(body["mark"]) == 12
    assert CHAT not in str(body) and CHAT not in caplog.text and CHAT not in str(result)


@pytest.mark.parametrize("tool", ["hello", "room_executor_register", "room_instance_hello"])
async def test_a_refused_sign_in_stays_refused_and_leaves_its_code(sqlite_db, tool):
    await _enter(session="DOT")
    again = await _enter(tool, session="DOT")  # The same conversation gives no right to the name.
    assert again["isError"] and "registration_conflict" in str(again["content"])
    first, second = await _records(sqlite_db)
    assert second["outcome"] == "registration_conflict" and second["mark"] == first["mark"]


async def test_the_mark_tells_conversations_apart_and_depends_on_the_salt(sqlite_db, monkeypatch):
    await _enter(session="DOT")
    await _enter(session="codex-1", chat="another", agent="openai-mcp/1.0.0 (Codex)")
    monkeypatch.setenv("ROOM_OAUTH_KEY", SALT[::-1])
    await _enter(session="DOT")
    first, codex, resalted = await _records(sqlite_db)
    assert len({first["mark"], codex["mark"], resalted["mark"]}) == 3
    assert codex["codex"] and not first["codex"]


async def test_absent_id_or_salt_is_recorded_without_a_mark(sqlite_db, monkeypatch):
    await _enter(session="DOT", chat=None)
    monkeypatch.setenv("ROOM_OAUTH_KEY", "")
    await _enter(session="DOT")
    absent, unsalted = await _records(sqlite_db)
    assert (absent["present"], absent["mark"]) == (False, None)
    assert (unsalted["present"], unsalted["mark"]) == (True, None)


async def test_other_accounts_are_not_recorded(sqlite_db):
    assert not (await _enter(token=CLAUDE, session="c1")).get("isError")
    assert await _records(sqlite_db) == []


async def test_a_failed_record_does_not_refuse_the_sign_in(sqlite_db, monkeypatch, caplog):
    def broken():
        raise RuntimeError(CHAT)

    monkeypatch.setattr(session_probe, "get_session", broken)
    result = await _enter(session="DOT")
    assert not result.get("isError"), result
    assert "probe not recorded: RuntimeError" in caplog.text and CHAT not in caplog.text


@pytest.mark.parametrize("refused", [False, True])
async def test_a_hanging_record_is_cancelled_and_the_answer_goes_out(sqlite_db, monkeypatch, caplog, refused):
    if refused:
        await _enter(session="DOT")
    closed = []

    @asynccontextmanager
    async def hanging():
        try:
            await asyncio.Event().wait()
            yield
        finally:
            closed.append(True)

    monkeypatch.setattr(session_probe, "get_session", hanging)
    monkeypatch.setattr(session_probe, "WRITE_TIMEOUT_S", 0.05)
    result = await asyncio.wait_for(_enter(session="DOT"), 10)
    assert bool(result.get("isError")) is refused
    assert ("registration_conflict" in str(result["content"])) is refused
    assert closed == [True] and "probe not recorded: TimeoutError" in caplog.text
