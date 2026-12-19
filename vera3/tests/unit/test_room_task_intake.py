"""room_task_intake: приём поручения из чата dot без сервисного токена, идемпотентно."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from vera_mcp.room_intake_tool import room_principal, room_task_intake
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow

pytestmark = pytest.mark.asyncio

SOURCE = "Sentinel_synthetic_intake_1"
ORIGIN = {"channel": "chatgpt", "message": SOURCE}
RECIPIENT = {"channel": "chatgpt", "reply_to": SOURCE}
ROOM_DOT = "room-dot-0123456789-0123456789-xy"


@pytest.fixture(autouse=True)
def _env(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.delenv("OFFICE_ROOM", raising=False)
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", "veranda_bot:Veranda:" + "v" * 40)
    return sqlite_db


def _ctx(actor: str | None) -> SimpleNamespace:
    scope = {} if actor is None else {"mcp_client": actor}
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope=scope)))


async def _intake(actor: str | None = "dot", body: str = "Проверить афишу на завтра"):
    return await room_task_intake(client_task_id=SOURCE, title="Афиша", body=body,
                                  origin=ORIGIN, result_recipient=RECIPIENT, ctx=_ctx(actor))


async def _count(model) -> int:
    async with get_session() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar() or 0


async def test_same_payload_twice_is_one_origin_row_and_one_task():
    first, second = await _intake(), await _intake()
    assert first["created"] and not second["created"]
    assert first["task_id"] == second["task_id"]
    assert await _count(RoomTaskOriginRow) == await _count(RoomTaskRow) == 1
    assert await _count(RoomMessageRow) == 1


async def test_different_payload_with_same_source_id_is_payload_mismatch():
    await _intake()
    with pytest.raises(ValueError, match="payload_mismatch"):
        await _intake(body="Совсем другое поручение")
    assert await _count(RoomTaskOriginRow) == 1


async def test_actor_is_recorded_as_creator_and_room_author():
    made = await _intake()
    async with get_session() as s:
        origin = (await s.execute(select(RoomTaskOriginRow))).scalar_one()
        task = await s.get(RoomTaskRow, ("main", made["task_id"]))
    assert (origin.creator_principal, origin.client_task_id) == ("dot", SOURCE)
    assert origin.origin == ORIGIN and origin.result_recipient == RECIPIENT
    assert task.created_by == "dot" and task.project == "Vera"
    assert f"office:dot:{SOURCE}" in [r["ref"] for r in task.refs]
    assert task.responsible == "Server_Dispatcher" and "owner_dispatch: dot" not in str(task.refs)


async def test_same_source_id_from_other_actor_is_separate_namespace():
    mine, theirs = await _intake("dot"), await _intake("codex")
    assert mine["created"] and theirs["created"] and mine["task_id"] != theirs["task_id"]


@pytest.mark.parametrize("actor", [None, "unknown", "hub/dot", "veranda_bot", "office_dashboard"])
async def test_unauthenticated_or_reserved_actor_is_rejected(actor):
    with pytest.raises(PermissionError):
        await _intake(actor)
    assert await _count(RoomTaskOriginRow) == 0


async def test_registry_name_cannot_be_taken_by_room_actor(monkeypatch):
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", "shop_bot:Shop:" + "s" * 40)
    with pytest.raises(PermissionError):
        room_principal("shop_bot", "Vera")
    assert room_principal("dot", "Vera").name == "dot"


async def _call(token: str | None) -> httpx.Response:
    app = build_app()
    headers = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json",
               **({"Authorization": f"Bearer {token}"} if token else {})}
    args = {"client_task_id": SOURCE, "title": "Афиша", "body": "Проверить афишу",
            "origin": ORIGIN, "result_recipient": RECIPIENT}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "room_task_intake", "arguments": args}}
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c):
        return await c.post("/mcp", json=rpc, headers=headers)


async def test_over_http_room_token_creates_and_no_token_is_401(monkeypatch):
    monkeypatch.setenv("MCP_TOKENS", "claude:owner-token-0123456789-0123456789")
    monkeypatch.setenv("ROOM_TOKENS", f"dot:{ROOM_DOT}")
    assert (await _call(None)).status_code == 401
    assert (await _call("wrong-token-0123456789-0123456789")).status_code == 401
    assert await _count(RoomTaskOriginRow) == 0
    result = (await _call(ROOM_DOT)).json()["result"]
    assert result.get("isError") is not True, result
    assert result["structuredContent"]["created"] is True
    async with get_session() as s:
        assert (await s.execute(select(RoomTaskOriginRow.creator_principal))).scalar_one() == "dot"
