"""Срочная задача из голоса на живом Postgres: два исполнителя — один держатель.

На SQLite `SELECT … FOR UPDATE` пуст, и два одновременных `claim` там оба
«побеждают» (проверено 10.10.2026 на SQLite-фикстуре юнит-тестов) — поэтому
гарантия проверяется здесь. Комната `voice-test`, не `main`.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("VOICE_HELP_ROOM", "voice-test")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import (
        models_voice,  # noqa: F401 - register table before schema reset
    )
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.mark.usefixtures("pg_db")
async def test_two_executors_on_help_task_one_holder():
    from vera_shared.room.tasks import TaskBusy, claim
    from vera_shared.voice_help.room_intake import open_help_task

    task_id = await open_help_task(command_id="vc-pg", event_id=1,
                                   instruction="упал деплой", source={})
    results = await asyncio.gather(
        *(claim(room="voice-test", task_id=task_id, agent=a, lease_seconds=60)
          for a in ("claude", "codex")), return_exceptions=True)
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1 and winners[0]["fencing_token"] == 1
    assert all(isinstance(r, TaskBusy) for r in results if not isinstance(r, dict))


async def test_two_voice_tasks_and_duplicate_wakes_pg(pg_db, monkeypatch):
    """Separate tasks run before either finishes; duplicate wakes never gain a second fence."""
    from types import SimpleNamespace

    from bot_telegram.dispatcher import dispatch_one
    from vera_mcp.room_handoff_tools import room_task_handoff_accept
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_voice import VoiceCommandRow
    from vera_shared.room import messages, tasks
    from vera_shared.timeutil import utc_naive_now

    room = "voice-test"
    monkeypatch.setenv("ROOM_NAMES", room)
    monkeypatch.setenv("VOICE_HELP_ROOM", room)
    ids = ["help-vc-receiver-a", "help-vc-receiver-b"]
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "dot"})))
    for tid in ids:
        cmd = tid.removeprefix("help-")
        await tasks.open_task(room=room, task_id=tid, agent="vera", title="synthetic",
                              paths=None, project="Vera", priority=0, auto_pickup=True,
                              refs=[{"kind": "voice_command", "ref": cmd}])
        async with get_session() as s:
            s.add(VoiceCommandRow(command_id=cmd, task_id=tid, spoken_at=utc_naive_now(),
                                  source={"guard": "own", "guard_version": 2}, confidence=0.99))

    receivers = [asyncio.create_task(room_task_handoff_accept(
        tid, ctx, room, session=f"voice-{i}", receive_voice_dispatch=True))
        for tid in ids for i in range(3)]
    try:
        for _ in range(30):
            if all(call.done() for call in receivers):
                break
            await dispatch_one()
            await asyncio.sleep(0.1)
        results = await asyncio.wait_for(asyncio.gather(*receivers), timeout=3)
    finally:
        for call in receivers:
            call.cancel()
        await asyncio.gather(*receivers, return_exceptions=True)
    winners = [v["task"] for v in results if v["ok"]]
    assert sorted((t["task_id"], t["fencing_token"]) for t in winners) == [(t, 2) for t in ids]
    assert [v for v in results if not v["ok"]] == [{"ok": False, "state": "already_taken"}] * 4
    for tid in ids:
        ack = await messages.history(room=room, task_id=tid, kind="ack", limit=10)
        assert len(ack) == 1 and ack[0]["in_reply_to"] == f"dispatch-{tid}"
