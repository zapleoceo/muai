"""Поле responsible: открытие, обновление, лимиты, показ на /tasks."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from vera_mcp import room_tools as r
from vera_shared.room.task_fields import clean_responsible

NOW = datetime(2026, 10, 9, 12, 0)


def ctx(client: str):
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


CLAUDE = ctx("claude")


def test_clean_responsible_strips_and_limits():
    assert clean_responsible("  Дима ") == "Дима"
    assert clean_responsible("   ") is None
    assert clean_responsible(None) is None
    with pytest.raises(ValueError):
        clean_responsible("x" * 129)


@pytest.mark.asyncio
async def test_open_and_update_set_responsible(sqlite_db):
    opened = await r.room_task_open("t1", CLAUDE, responsible=" Дима ", project="Vera", next_action="Review draft", auto_pickup=True)
    assert opened["task"]["responsible"] == "Дима"
    claimed = await r.room_task_claim("t1", CLAUDE)
    token = claimed["task"]["fencing_token"]
    assert claimed["task"]["responsible"] == "claude"  # взявший сменяет прежнее имя
    same = await r.room_task_update("t1", token, CLAUDE, responsible="")
    assert same["task"]["responsible"] == "claude"
    changed = await r.room_task_update("t1", token, CLAUDE, responsible="codex")
    assert changed["task"]["responsible"] == "codex"
    listed = (await r.room_tasks())["tasks"]
    assert listed[0]["responsible"] == "codex"
    with pytest.raises(ToolError, match="responsible"):
        await r.room_task_open("t2", CLAUDE, project="Vera", next_action="Review", auto_pickup=True)






@pytest.mark.asyncio
async def test_name_follows_the_holder_and_leaves_with_him(sqlite_db):
    await r.room_task_open("f1", CLAUDE, responsible="broker-codex", project="Vera", next_action="Fix", auto_pickup=True)
    first = await r.room_task_claim("f1", CLAUDE)
    assert first["task"]["responsible"] == "claude"
    back = await r.room_task_release("f1", first["task"]["fencing_token"], CLAUDE, status="open")
    assert back["task"]["responsible"] is None
    second = await r.room_task_claim("f1", ctx("codex"))
    assert second["task"]["responsible"] == "codex"
    done = await r.room_task_release("f1", second["task"]["fencing_token"], ctx("codex"), status="blocked")
    assert done["task"]["responsible"] == "codex"  # ждёт его же, имя остаётся


@pytest.mark.asyncio
async def test_a_name_that_already_means_the_holder_stays(sqlite_db):
    await r.room_task_open("f2", CLAUDE, responsible="Claude", project="Vera", next_action="Fix", auto_pickup=True)
    claimed = await r.room_task_claim("f2", CLAUDE)
    assert claimed["task"]["responsible"] == "Claude"

