"""Диспетчер офиса на живом Postgres: квитанция, гонка двух проходов, очередь >50.

SQLite не воспроизводит `FOR UPDATE SKIP LOCKED` и приведение JSON к тексту, поэтому
эти гарантии проверяются здесь. Комната `voice-test`, не `main`.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
ROOM = "voice-test"

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("RUN_INTEGRATION_TESTS") or os.environ.get("TEST_DATABASE_URL")),
        reason="Set TEST_DATABASE_URL (or RUN_INTEGRATION_TESTS=1)"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _open(task_id: str, refs: list[dict] | None = None) -> None:
    from vera_shared.room import tasks

    await tasks.open_task(room=ROOM, task_id=task_id, agent="vera", title="починить бота",
                          paths=None, project="Vera", priority=1, auto_pickup=True, refs=refs)


async def _dispatch_ids() -> list[str]:
    from vera_shared.room.messages import history

    return [m["message_id"] for m in await history(room=ROOM, limit=500)
            if m["message_id"].startswith("dispatch-")]


async def _row(task_id: str) -> dict:
    from vera_shared.room.queue_list import list_tasks

    return next(t for t in await list_tasks(room=ROOM, status=None, limit=500)
                if t["task_id"] == task_id)


@pytest.mark.usefixtures("pg_db")
async def test_receipt_releases_open_and_no_ack_keeps_waiting():
    from bot_telegram.dispatcher import dispatch_one
    from vera_shared.room.messages import post_message

    await _open("T1")
    assert await dispatch_one() is True
    row = await _row("T1")
    assert row["status"] == "in_progress" and row["lease_holder"] == "vera"
    assert row["waiting_until"] is not None
    assert await dispatch_one() is False  # квитанции нет — задача не отпущена

    await post_message(room=ROOM, message_id="ack-T1", from_agent="dot", to_agent="vera",
                       task_id="T1", status="ack", in_reply_to="dispatch-T1", body="ок")
    assert await dispatch_one() is True
    row = await _row("T1")
    assert row["status"] == "in_progress" and row["lease_holder"] == "vera"
    assert row["pending_handoff_to"] == "dot" and row["fencing_token"] == 1
    assert await _dispatch_ids() == ["dispatch-T1"]


@pytest.mark.usefixtures("pg_db")
async def test_offer_accept_bumps_token_and_concurrent_accept_has_one_winner():
    from bot_telegram.dispatcher import dispatch_one
    from vera_shared.room import handoff
    from vera_shared.room.messages import post_message
    from vera_shared.voice_help.tracking import task_holder

    await _open("T1")
    await dispatch_one()
    await post_message(room=ROOM, message_id="ack-T1", from_agent="dot", to_agent="vera",
                       task_id="T1", status="ack", in_reply_to="dispatch-T1", body="ок")
    await dispatch_one()
    assert await task_holder(ROOM, "T1") == (None, "in_progress")
    results = await asyncio.gather(
        *(handoff.accept(room=ROOM, task_id="T1", agent="dot") for _ in range(2)),
        return_exceptions=True)
    assert len([r for r in results if isinstance(r, dict)]) == 1
    assert all(isinstance(r, handoff.HandoffError) for r in results if not isinstance(r, dict))
    row = await _row("T1")
    assert (row["lease_holder"], row["fencing_token"]) == ("dot", 2)
    assert await task_holder(ROOM, "T1") == ("dot", "in_progress")


@pytest.mark.usefixtures("pg_db")
async def test_concurrent_dispatch_one_exactly_one_post_and_fencing():
    from bot_telegram.dispatcher import dispatch_one

    await _open("T1")
    results = await asyncio.gather(dispatch_one(), dispatch_one(), return_exceptions=True)
    assert not [r for r in results if isinstance(r, Exception)], results
    assert sorted(results) == [False, True]
    assert await _dispatch_ids() == ["dispatch-T1"]
    row = await _row("T1")
    assert row["lease_holder"] == "vera" and row["fencing_token"] == 1


@pytest.mark.usefixtures("pg_db")
async def test_concurrent_claim_of_same_task_one_winner():
    from vera_shared.room.tasks import TaskBusy, claim

    await _open("T1")
    results = await asyncio.gather(
        *(claim(room=ROOM, task_id="T1", agent=a, lease_seconds=60)
          for a in ("vera", "codex")), return_exceptions=True)
    winners = [r for r in results if isinstance(r, dict)]
    assert len(winners) == 1 and winners[0]["fencing_token"] == 1
    assert all(isinstance(r, TaskBusy) for r in results if not isinstance(r, dict))


@pytest.mark.usefixtures("pg_db")
async def test_queue_over_candidates_limit_new_task_still_dispatched():
    from bot_telegram.dispatcher import dispatch_one

    for i in range(55):
        await _open(f"D{i:02d}", [{"kind": "source", "ref": "dispatched: dispatch-x"}])
    await _open("NEW")
    assert await dispatch_one() is True
    assert await _dispatch_ids() == ["dispatch-NEW"]


@pytest.mark.usefixtures("pg_db")
async def test_owner_office_route_requires_creator_and_exact_marker(monkeypatch):
    from bot_telegram.dispatcher import dispatch_one
    from vera_shared.office import intake
    from vera_shared.office.acl import OfficePrincipal
    from vera_shared.room import tasks

    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "169510539")
    monkeypatch.setenv("OFFICE_OWNER_DISPATCH_CHATS", "-1002884053196")
    for task_id, creator, marker in (
        ("foreign", "vera", "owner_dispatch: dot"),
        ("near", "veranda_bot", "owner_dispatch: dot-extra"),
    ):
        await tasks.open_task(
            room=ROOM, task_id=task_id, agent=creator, title="owner request", paths=None,
            project="Veranda", auto_pickup=True,
            refs=[{"kind": "source", "ref": marker}])
    made = await intake.create_task(
        OfficePrincipal(name="veranda_bot", project="Veranda"), "owner-pg", "owner request",
        "owner request", {"channel": "telegram", "chat": "-1002884053196",
                          "message": 12885, "from_id": 169510539},
        {"channel": "telegram", "chat": "-1002884053196", "reply_to": 12885})
    # Приём больше не повышает карточку по origin (T2): маркер ставит исполнитель,
    # диспетчер по-прежнему сверяет неизменяемый origin.
    held = await tasks.claim(room=ROOM, task_id=made["task_id"], agent="alice",
                             lease_seconds=300)
    await tasks.update(room=ROOM, task_id=made["task_id"], agent="alice",
                       fencing_token=held["fencing_token"], auto_pickup=True,
                       refs=[{"kind": "source", "ref": "owner_dispatch: dot"}])
    await tasks.release(room=ROOM, task_id=made["task_id"], agent="alice",
                        fencing_token=held["fencing_token"], status="open")
    assert await dispatch_one() is True
    assert await _dispatch_ids() == [f"dispatch-{made['task_id']}"]


@pytest.mark.usefixtures("pg_db")
async def test_dashboard_delivery_keeps_its_recipient_without_starving_voice():
    from bot_telegram.dispatcher import dispatch_one
    from vera_shared.room import tasks
    from vera_shared.room.task_queue import CANDIDATES

    for i in range(CANDIDATES + 1):
        await tasks.open_task(room=ROOM, task_id=f"vera-inbox-{i}", agent="office_dashboard",
                              title="Inbox", paths=None, project="Vera", priority=1,
                              auto_pickup=True, responsible="PM_Astra_Cloud")
    await _open("voice-after-inbox")
    assert await dispatch_one()
    assert await _dispatch_ids() == ["dispatch-voice-after-inbox"]
    assert not await dispatch_one()
    assert (await _row("vera-inbox-0"))["lease_holder"] is None


@pytest.mark.usefixtures("pg_db")
async def test_two_dispatchers_ask_duet_once_and_make_one_offer(monkeypatch):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from bot_telegram import (
        dispatch_delivery,
        dispatch_handoff,
        dispatch_state,
        dispatcher,
    )
    from sqlalchemy import select
    from vera_mcp import duet_wake
    from vera_shared import duet_wake as target
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.db.models_room import RoomTaskEventRow
    from vera_shared.db.models_voice import VoiceCommandRow
    from vera_shared.room import handoff, tasks
    from vera_shared.timeutil import utc_naive_now
    from vera_shared.voice_help.fast_receive import receive_state

    now = [utc_naive_now()]
    for module in (dispatcher, dispatch_delivery, dispatch_handoff):
        monkeypatch.setattr(module, "utc_naive_now", lambda: now[0])
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", AsyncMock(return_value=None))
    monkeypatch.setattr(dispatch_state.random, "uniform", lambda a, b: 1.0)
    task = "help-vc-race"
    await tasks.open_task(room=ROOM, task_id=task, agent="vera", title="synthetic", project="Vera", priority=0,
                          paths=None, auto_pickup=True, refs=[{"kind": "voice_command", "ref": "vc-race"}])
    async with get_session() as s:
        s.add(VoiceCommandRow(command_id="vc-race", task_id=task, spoken_at=utc_naive_now(), kind="command",
                              source={"guard": "own", "guard_version": 2}, confidence=0.99,
                              instruction="Какой сегодня актуальный курс гривны к доллару?"))

    async def both():
        results = await asyncio.gather(*(dispatcher.dispatch_one() for _ in range(2)), return_exceptions=True)
        assert not [r for r in results if isinstance(r, Exception)], results

    await both()
    now[0] += timedelta(seconds=31)
    await both()
    assert sorted(await _dispatch_ids()) == [f"dispatch-{task}", f"dispatch-{task}-claude-duet"]

    setting = target.WakeSetting(target.WakeTarget("claude-duet", "trig_01ABC", "synthetic"), "server")
    fire = AsyncMock(return_value=200)
    monkeypatch.setattr(target, "fire", fire)
    monkeypatch.setattr(target, "current_setting", AsyncMock(return_value=setting))
    await asyncio.gather(duet_wake.wake_for_voice(), duet_wake.wake_for_voice())
    await asyncio.gather(*duet_wake._pending)
    assert fire.await_count == 1
    async with get_session() as s:
        assert len(list(await s.scalars(select(ConsoleStudioItemRow).where(
            ConsoleStudioItemRow.kind == duet_wake.VOICE_WAKE)))) == 1

    await asyncio.gather(*(receive_state(room=ROOM, task_id=task, actor=a) for a in ("dot", "claude-duet")))
    await both()
    await both()
    async with get_session() as s:
        offers = [e.data for e in await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == task, RoomTaskEventRow.kind == "handoff_offer"))]
    assert len(offers) == 1 and offers[0]["action"] == "offer"
    row = await _row(task)
    assert row["lease_holder"] == "vera" and row["pending_handoff_to"] == offers[0]["to"]
    results = await asyncio.gather(*(handoff.accept(room=ROOM, task_id=task, agent=a)
                                     for a in ("dot", "claude-duet")), return_exceptions=True)
    assert len([r for r in results if isinstance(r, dict)]) == 1


async def test_voice_ack_notifies_only_after_commit(pg_db):
    import asyncpg
    from vera_shared.db.engine import get_session
    from vera_shared.room.messages import add_message

    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", "", 1))
    seen = asyncio.Queue()
    await conn.add_listener("voice_dispatch_ack", lambda *args: seen.put_nowait(args[-1]))
    try:
        task_id = "help-vc-pg-notify"
        await _open(task_id)
        async with get_session() as db:
            await add_message(db, room=ROOM, task_id=task_id, message_id="test-ack",
                              from_agent="dot", to_agent="vera", status="ack",
                              in_reply_to=f"dispatch-{task_id}", body="Получено.")
            assert seen.empty()
        assert await asyncio.wait_for(seen.get(), timeout=2) == ROOM
    finally:
        await conn.close()
