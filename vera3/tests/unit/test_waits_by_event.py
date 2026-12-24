"""Ожидание кончается вместе с событием, а не по старому сроку, и только если связь с событием доказана."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.pm_supervision import reconcile_office
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    owner_actions,
    questions,
    task_progress,
    task_queue,
    task_wait,
    tasks,
    watchdog,
)
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.privacy import reading_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, DEP, CARD, OLD = "main", "dep-new-20261223", "waiter-20261222", "dep-old-20261201"
DAY = 86_400
WHO = {"room": R, "agent": "claude"}


async def held(key: str, project: str = "muai", **fields) -> None:
    await tasks.open_task(room=R, task_id=key, agent="dot", title=key, paths=None, project=project,
                          auto_pickup=True, next_action="do", responsible="dot")
    await tasks.claim(task_id=key, lease_seconds=600 if key == CARD else 14_400, **WHO)
    await change(key, **fields)


async def change(key: str, **fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, key))
        for name, value in fields.items():
            setattr(row, name, value)


async def card(key: str = CARD) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, (R, key))


async def wait(reason: str = f"жду карточку {DEP}.", **kw) -> dict:
    return await task_wait.wait(task_id=CARD, fencing_token=1, until_seconds=DAY, reason=reason, **WHO, **kw)


async def finish(key: str = DEP) -> None:
    await tasks.release(task_id=key, fencing_token=1, status="done", **WHO)


async def later() -> list[str]:
    """Проход сторожа, когда аренда ждущей карточки уже кончилась, а срок ожидания ещё далеко."""
    now = utc_naive_now() + timedelta(minutes=30)
    await watchdog.run_once(now)
    return await reconcile_office(now)


async def returns() -> int:
    async with get_session() as s:
        found = await s.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == CARD, RoomTaskEventRow.kind == "watchdog_action"))
        return sum((data or {}).get("action") == "pm_requeue" for data in found)


@pytest.mark.parametrize("project", ["muai", "Vera"])
@pytest.mark.parametrize("named", ["reason", "decision_owner"])
async def test_finished_card_ends_the_wait_once(sqlite_db, project, named):
    await held(DEP)
    await held(CARD, project, depends_on=[DEP])
    await wait(**({} if named == "reason" else {"reason": "результат соседа", "decision_owner": DEP}))
    await later()
    assert (await card()).waiting_until  # рано: зависимость ещё в работе
    await finish()
    await later()
    row = await card()
    assert (row.status, row.lease_holder, row.waiting_until, row.waiting_reason) == ("open", None, None, None)
    await later()
    assert await returns() == 1


async def test_blocked_card_with_a_named_dependency_does_not_wait_for_its_timer(sqlite_db):
    await held(DEP)
    await held(CARD, depends_on=[DEP])
    await wait()
    await task_progress.set_state(task_id=CARD, fencing_token=1, state="blocked",
                                  reason=f"depends_on={DEP}", **WHO)
    await finish()
    await later()
    assert (await card()).status == "open"


async def test_live_lease_keeps_the_wait(sqlite_db):
    await held(DEP)
    await held(CARD, depends_on=[DEP])
    await wait()
    await finish()
    await reconcile_office(utc_naive_now() + timedelta(minutes=1))
    row = await card()
    assert row.lease_holder == "claude" and row.waiting_until


@pytest.mark.parametrize("case", ["other_reason", "finished_before", "cancelled", "personal", "work", "jira",
                                  "pause", "owner_pause", "snooze", "question", "hold", "review", "other_open"])
async def test_nothing_else_ends_the_wait(sqlite_db, case):
    await held(DEP)
    await held(OLD)
    await held(CARD, depends_on=[DEP])
    if case == "finished_before":
        await finish()
    if case == "question":
        await questions.ask(task_id=CARD, fencing_token=1, question="?", **WHO)
    await wait("жду окно выкладки" if case == "other_reason" else f"жду {DEP}")
    if case == "cancelled":
        await change(DEP, status="cancelled")
    elif case != "finished_before":
        await finish()
    fields = {"personal": {"personal": True}, "work": {"project": "itstep"}, "pause": {"priority": 3},
              "jira": {"refs": [{"kind": "jira", "ref": "X-1"}]}, "hold": {"recovery_hold": True},
              "other_open": {"depends_on": [DEP, OLD]}}
    await change(CARD, **fields.get(case, {}))
    if case == "owner_pause":
        await owner_actions.pause_by_owner(room=R, task_id=CARD, reason="r")
    if case == "snooze":
        await snooze_by_owner(room=R, task_id=CARD, reason="r", span=timedelta(days=2))
    if case == "review":
        await task_progress.set_state(task_id=CARD, fencing_token=1, state="review", reason="r", **WHO)
    await later()
    assert (await card()).waiting_until and not await returns()


async def test_answer_ends_the_wait_its_author_set_for_it(sqlite_db):
    await held(CARD)
    asked = await questions.ask(task_id=CARD, fencing_token=1, question="Какой?", **WHO)
    await wait("жду ответа")
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))
    assert (await questions.answer(room=R, task_id=CARD, qid=asked["qid"], text="Первый"))[1]
    assert not (await card()).waiting_until
    assert (await task_queue.next_task(room=R, agent="codex", project=None, lease_seconds=60,
                                       session=None, account=None))["task_id"] == CARD


@pytest.mark.parametrize("before", [True, False])
async def test_answer_keeps_a_wait_for_something_else(sqlite_db, before):
    await held(CARD)
    if before:
        await wait("жду сборку")
    asked = await questions.ask(task_id=CARD, fencing_token=1, question="Какой?", **WHO)
    if not before:
        await wait("жду сборку", decision_owner="ci")
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))
    await questions.answer(room=R, task_id=CARD, qid=asked["qid"], text="Первый")
    assert (await card()).waiting_until


async def test_waiting_card_is_not_listed_as_free(sqlite_db):
    await held(CARD)
    await wait()
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))

    async def keys(queue):
        return [t["task_id"] for t in await task_queue.list_tasks(room=R, status=None, limit=9, queue=queue)]

    assert await keys("open") == [CARD] and await keys("unclaimed") == []
    await change(CARD, waiting_until=utc_naive_now() - timedelta(seconds=1))
    assert await keys("unclaimed") == [CARD]


@pytest.mark.parametrize("report", ["progress", "note"])
async def test_report_says_that_it_ended_the_wait(sqlite_db, report):
    await held(CARD)
    await wait()

    async def send():
        if report == "note":
            return await tasks.update(task_id=CARD, fencing_token=1, note="шаг", **WHO)
        return await task_progress.progress(task_id=CARD, fencing_token=1, result="шаг", **WHO)

    assert "сняла ожидание" in (await send())["wait_hint"]
    assert "wait_hint" not in await send()


async def test_wait_names_the_card_that_cannot_wake_it(sqlite_db):
    await held(DEP)
    await held(OLD)
    await held(CARD, depends_on=[OLD])
    assert DEP in (await wait())["wait_hint"] and "depends_on" in (await wait())["wait_hint"]
    await change(CARD, depends_on=[DEP])
    assert "wait_hint" not in await wait()
    await finish()
    assert "уже закончена" in (await wait())["wait_hint"]
    await change(DEP, personal=True)
    with reading_as(False):
        assert "wait_hint" not in await wait()
