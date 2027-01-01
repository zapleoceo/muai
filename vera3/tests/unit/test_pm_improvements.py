"""PM opens a card for what the executor lacks. The stopped card waits for it and returns by itself."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_supervision
from dashboard.console import pm_blocks
from dashboard.console.department import roles
from sqlalchemy import select
from test_pm_blocks import (
    _block,
    _event,
    _finish_blocked,
    _questions,
    _reply,
    _row,
    _sent,
)
from test_pm_server_role import _finish, _run
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office import pm_owner_choice
from vera_shared.room import task_cancel
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
LACK = "доступ на чтение журналов сборки. Проверка: журнал открывается"


@pytest.fixture
def events(monkeypatch):
    found = {}

    async def enqueue(role, source, kind, external_id, payload, *, priority="batch", rank=2):
        return found.setdefault((kind, external_id), {"id": external_id, "kind": kind, "data": {"payload": payload}})

    monkeypatch.setattr(roles, "enqueue", enqueue)
    monkeypatch.setenv("PM_ENGINE", "on")
    return found


async def _open(events, key="t"):
    await _block(key, reason="нет доступа к журналам сборки")
    event = await _event(events, key)
    await _finish(await _run(event, _reply("lack", text=LACK)))
    return (await _row(key)).depends_on[0]


async def _set(fields):
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        for name, value in fields.items():
            setattr(row, name, value)


async def _close(key, status):
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", key))).status = status


async def test_a_lack_becomes_one_card_and_the_work_returns_after_it(sqlite_db, events):
    lack = await _open(events)
    card, stopped = await _row(lack), await _row()
    assert card.status == "open" and card.auto_pickup and card.project == "muai" and LACK in card.next_action
    assert "решает владелец" in card.next_action
    async with get_session() as db:
        assert card.responsible == "PM" and not await pm_owner_choice.owner_assigned(db, card)
    assert stopped.status == "blocked" and stopped.depends_on == [lack] and not await _questions()
    count = len(events)
    await pm_blocks.intake()
    assert len(events) == count  # the link itself is not a new block
    await _block("second")
    second = await _event(events, "second")
    assert [row["id"] for row in _sent(await pm_blocks.prepare(second))["improvements"]] == [lack]
    assert isinstance(await _run(second, _reply("lack", "pm-lack-0", LACK)), roles.Again)
    await _finish(await _run(second, _reply("lack", lack, LACK)))
    assert (await _row("second")).depends_on == [lack]
    late = utc_naive_now() + timedelta(minutes=20)
    await pm_supervision.reconcile_office(late)
    assert (await _row()).status == "blocked"
    await _close(lack, "done")
    await pm_supervision.reconcile_office(late + timedelta(minutes=20))
    assert (await _row()).status == (await _row("second")).status == "open"


@pytest.mark.parametrize("size", [500, 2000])
async def test_a_long_reason_still_opens_the_improvement(sqlite_db, events, size):
    await _block("t", reason="ПРАВКИ НЕ ОТПРАВЛЕНЫ " + "ж" * 3000)
    await _finish(await _run(await _event(events, "t"), _reply("lack", text="н" * size)))
    card = await _row((await _row("t")).depends_on[0])
    assert "ПРАВКИ НЕ ОТПРАВЛЕНЫ " + "ж" * 3000 in card.next_action
    assert "н" * size in card.next_action
    assert "решает владелец" in card.next_action


@pytest.mark.parametrize("personal", [False, True])
async def test_a_cancelled_improvement_is_read_again(sqlite_db, events, personal):
    lack = await _open(events)
    first = await _event(events)
    await _set({"personal": personal})
    cancelled = "Подтверждение не требуется для внутреннего отчёта"
    await task_cancel.cancel(room="main", task_id=lack, agent="pm", fencing_token=0, reason=cancelled)
    async with get_session() as db:
        dependency = await db.get(RoomTaskRow, ("main", lack))
        dependency.personal = True
    event = await _event(events)
    assert event is not first and (await _row()).depends_on == []
    request = _sent(await pm_blocks.prepare(event))
    assert "отменена" in request["reason"] and cancelled not in request["reason"] and lack not in request["reason"]
    assert "improvements" not in request
    async with get_session() as db:
        count = len(list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "blocked"))))
    await _finish(await _run(event, _reply("lack", text=LACK)))
    question, = await _questions()
    assert question.task_id == "t"
    assert cancelled not in question.question and lack not in question.question
    assert not (await _row()).depends_on and (await _row(lack)).status == "cancelled"
    await pm_blocks.intake()
    async with get_session() as db:
        assert len(list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "blocked")))) == count


@pytest.mark.parametrize("hold", [{"priority": 3}, {"waiting_decision_owner": "owner"}])
async def test_a_held_card_keeps_its_cancelled_improvement_until_the_hold_ends(sqlite_db, events, hold):
    lack = await _open(events)
    before = {name: getattr(await _row(), name) for name in hold}
    await _set(hold)
    await _close(lack, "cancelled")
    await pm_blocks.intake()
    assert (await _row()).depends_on == [lack]
    await _set(before)
    await pm_blocks.intake()
    assert (await _row()).depends_on == []


async def test_a_pause_during_the_answer_does_not_lose_the_lack(sqlite_db, events):
    await _block(reason="нет доступа к журналам сборки")
    event = await _event(events)
    done = await _run(event, _reply("lack", text=LACK))
    await _set({"priority": 3})
    with pytest.raises(pm_blocks.Held):
        await _finish(done)
    await _set({"priority": 2})
    await _finish(await _run(event, _reply("lack", text=LACK)))
    assert (await _row()).depends_on


async def test_an_improvement_asks_instead_of_opening_another(sqlite_db, events):
    lack = await _open(events)
    await _block(lack, reason="нужен доступ")
    event = await _event(events, lack)
    assert "improvements" not in _sent(await pm_blocks.prepare(event))
    await _finish(await _run(event, _reply("lack", text=LACK)))
    question, = await _questions()
    assert question.task_id == lack and not (await _row(lack)).depends_on


@pytest.mark.parametrize("author", ["claude", "owner", "office_dashboard", "intake", "svc-client", ""])
async def test_finished_no_code_work_is_closed_by_server(sqlite_db, events, author):
    note = "изменений в репозитории нет. Документ прочитан: порядок работы подтверждён"
    result = "Документ прочитан, порядок работы подтверждён для самостоятельного выполнения задач."
    await _finish_blocked("t", note, created_by=author, next_action="Прочитай документ и подтверди порядок работы")
    event = await _event(events, "t")
    assert note in _sent(await pm_blocks.prepare(event))["reason"]
    await _finish(await _run(event, _reply("finished", text=result)))
    row = await _row("t")
    assert row.status == "done" and row.note == note and not row.lease_holder
    assert not row.depends_on and not await _questions()
    async with get_session() as db:
        assert not list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "t")))
        done, = await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "done"))
        assert done.text == note and done.data["owner_result"] == result
    count = len(events)
    await pm_blocks.intake()
    assert len(events) == count
    await _finish(await _run(event, _reply("finished", text=result)))
    async with get_session() as db:
        assert len(list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "done")))) == 1


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_an_improvement_goes_with_the_last_card_that_needs_it(sqlite_db, events, status):
    lack = await _open(events)
    await _block("second")
    await _finish(await _run(await _event(events, "second"), _reply("lack", lack, LACK)))
    await _close("t", status)
    await pm_blocks.intake()
    assert (await _row(lack)).status == "open"
    await _close("second", status)
    await pm_blocks.intake()
    row = await _row(lack)
    assert row.status == "cancelled" and "second" in row.note and not row.lease_holder


async def test_pm_reads_the_original_block_instead_of_the_child_note(sqlite_db, events):
    lack = await _open(events)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", lack))
        row.status, row.note = "cancelled", "Лишняя: инструмент уже есть"
    reason = _sent(await pm_blocks.prepare(await _event(events, "t")))["reason"]
    assert "нет доступа к журналам сборки" in reason
    assert "Лишняя: инструмент уже есть" not in reason and lack not in reason
