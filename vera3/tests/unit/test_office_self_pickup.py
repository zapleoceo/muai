"""Самоподбор: один путь на проект, своя очередь сессии, правила сторожа."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_presence, pm_supervision
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from test_inbox_dispatch import add
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.inbox import jobs, routing_gate
from vera_shared.inbox.delivery import delivery
from vera_shared.office import self_pickup
from vera_shared.office.dispatch import canary
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import questions, task_progress, task_queue, tasks, watchdog
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)


def _card(key, project="muai", **fields):
    return RoomTaskRow(room="main", task_id=key, created_by="dima", project=project,
                       **{"auto_pickup": True, "created_at": utc_naive_now() - HOUR} | fields)


async def _join(session, principal="dot"):
    joined = await register_instance(principal=principal, label=session, session=session,
                                     client_info={"session": session})
    return joined["instance"]


async def _next(agent="dot", instance=None, **fields):
    found = await task_queue.next_task(room="main", agent=agent, project=None, account=None,
                                       lease_seconds=600, instance=instance,
                                       **{"session": None} | fields)
    return found and found["task_id"]


async def _get(db, key):
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", key))


async def _messages(db):
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow)))


async def _held(db, key, **fields):
    await add(db, _card(key))
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=600)
    if fields:
        async with db() as s:
            row = await s.get(RoomTaskRow, ("main", key))
            for name, value in fields.items():
                setattr(row, name, value)


async def test_switch_leaves_one_path_per_project(monkeypatch):
    monkeypatch.delenv(self_pickup.ENV, raising=False)
    monkeypatch.setenv(canary.ENV, "muai,Office")
    assert self_pickup.self_pickup_projects() == {"muai", "academy"}
    assert self_pickup.is_self_pickup(" MUAI ") and not self_pickup.is_self_pickup(None)
    assert canary.canary_projects() == {"office"} and not canary.is_canary("muai")
    assert canary.accepts_offers("muai") and not canary.accepts_offers("vera")
    assert canary.executor_projects() == {"muai", "academy", "office"}
    monkeypatch.setenv(self_pickup.ENV, "")
    assert not self_pickup.self_pickup_projects() and canary.is_canary("muai")


async def test_old_card_is_taken_once_at_any_time(sqlite_db):
    await add(sqlite_db, _card("old", created_at=utc_naive_now() - timedelta(days=3),
                               responsible="Acer_Office"),
              Item(kind=jobs.DELIVERY, id="1", body={
                  "room": "main", "task": "old", "state": "sent", "target": "Acer_Office",
                  "at": "2026-12-22T00:00:00", "deadline": "2099-01-01T00:00:00"}))
    assert await _next("claude") == "old"
    assert await _next("codex") is None


async def test_named_card_is_seen_only_by_its_session(sqlite_db):
    await add(sqlite_db, _card("named", auto_pickup=False, responsible="Acer_Panel",
                               waiting_reason=ASSIGNED),
              _card("held", auto_pickup=False, responsible="Acer_Panel", waiting_reason="жду PM"),
              _card("legacy", "Office", auto_pickup=False, responsible="Acer_Panel",
                    waiting_reason=ASSIGNED))
    panel, other = await _join("Acer_Panel"), await _join("Acer_Office")
    assert await _next(instance=other, session="Acer_Panel") is None
    assert await _next(instance=panel) == "named"
    assert await _next(instance=panel) is None


async def test_named_personal_card_reaches_its_assignee(sqlite_db, monkeypatch):
    monkeypatch.setenv(self_pickup.ENV, "family")
    await add(sqlite_db, _card("p", "family", auto_pickup=False, responsible="Acer_Panel"))
    assert await _next(instance=await _join("Acer_Panel")) == "p"


async def test_expired_lease_frees_the_card_without_messages(sqlite_db):
    await _held(sqlite_db, "t")
    now = utc_naive_now()
    assert await watchdog.check_task("main", "t", now) == []
    (freed,) = await watchdog.check_task("main", "t", now + timedelta(minutes=11))
    row = await _get(sqlite_db, "t")
    assert freed.kind == "lease_expired" and (row.status, row.lease_holder) == ("open", None)
    assert row.fencing_token == 1 and not await _messages(sqlite_db)
    assert await _next("codex") == "t"
    with pytest.raises(tasks.StaleLease):
        await tasks.update(room="main", task_id="t", agent="claude", fencing_token=1, note="я тут")


async def test_freed_card_goes_on_with_its_late_holder_until_another_takes_it(sqlite_db):
    await _held(sqlite_db, "t")
    (freed,) = await watchdog.check_task("main", "t", utc_naive_now() + timedelta(minutes=11))
    assert freed.data["freed"]
    note = await tasks.update(room="main", task_id="t", agent="claude", fencing_token=1, note="готово")
    assert (note["lease_holder"], note["status"], note["fencing_token"]) == ("claude", "in_progress", 1)
    assert await _next("codex") is None


async def test_owner_pause_and_voice_dispatcher_keep_their_cards(sqlite_db):
    late = utc_naive_now() + timedelta(minutes=11)
    await _held(sqlite_db, "paused")
    await pause_by_owner(room="main", task_id="paused", reason="подождать")
    await _held(sqlite_db, "voice", lease_holder="vera")
    await _held(sqlite_db, "question")
    await questions.ask(room="main", task_id="question", agent="claude", fencing_token=1,
                        question="Какой вариант?")
    for key in ("paused", "voice", "question"):
        await watchdog.check_task("main", key, late)
        assert (await _get(sqlite_db, key)).lease_holder


@pytest.mark.parametrize("status", ["blocked", "in_progress"])
async def test_answer_after_a_lost_lease_goes_to_the_next_executor(sqlite_db, status):
    await _held(sqlite_db, "t")
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=1,
                                question="Какой вариант?")
    await questions.answer(room="main", task_id="t", qid=asked["qid"], text="Первый")
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t"))
        row.lease_until, row.status = utc_naive_now() - HOUR, status
    if status == "blocked":
        assert await free_ready_cards(utc_naive_now()) == ["t"]
    else:
        actions = await watchdog.check_task("main", "t", utc_naive_now())
        assert [action.kind for action in actions] == ["unblocked"]
    assert await _next("codex") == "t"


async def test_old_supervision_is_silent_and_a_finished_dependency_frees(sqlite_db):
    for key in ("dep", "stuck"):
        await _held(sqlite_db, key)
        await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=1,
                                      state="blocked", reason="depends_on=done")
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "dep"))).depends_on = ["done"]
        s.add(_card("done", status="done"))
        s.add(_card("free"))
    late = utc_naive_now() + 5 * HOUR
    assert not await pm_supervision.reconcile_office(late)
    assert not await pm_supervision._signal("main", "stuck", late)
    assert (await _get(sqlite_db, "dep")).status == "open"
    assert (await _get(sqlite_db, "stuck")).status == "open"
    await _held(sqlite_db, "silent", holder_session="Acer_Panel")
    assert not await pm_presence.check_presence(late) and not await _messages(sqlite_db)


async def test_ticket_ends_without_a_request(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, _card("t"), Item(kind=jobs.DELIVERY, id="t", body={
        "room": "main", "task": "t", "state": "queued", "at": jobs.stamp(now)}))
    async with sqlite_db() as s:
        item = await s.get(Item, (jobs.DELIVERY, "t"))
        task = await s.get(RoomTaskRow, ("main", "t"))
        assert not await delivery._advance(s, item, task, now, server_dispatcher=True)
        assert item.body["state"] == "protected"
        assert await routing_gate.server_pickup(s, "muai")
    assert not await _messages(sqlite_db)


async def test_prepared_card_needs_no_executor_online(sqlite_db):
    row = {"id": "studio-1", "project": "muai", "title": "Поле", "goal": "Поле", "event_id": None,
           "priority": 2, "trusted": False, "state": "running", "attempts": 1, "until": "9999",
           "sources": ["studio-1"], "brief": "Сделать поле", "models": ["sonnet"],
           "qa_required": False, "work_estimate": {"hours": 1, "reason": "Доработка поля"}}
    await add(sqlite_db, Item(kind=office_pm.KIND, id="studio-1", body=row))
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, row)
    card = await _get(sqlite_db, "studio-1")
    assert (card.responsible, card.auto_pickup) == (SERVER_DISPATCHER, True)
    assert not await _messages(sqlite_db)
    async with sqlite_db() as s:
        kinds = list(await s.scalars(select(RoomTaskEventRow.kind)))
    assert "created" in kinds
