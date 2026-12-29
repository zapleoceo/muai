"""Карточка на проверке скрыта от выдачи; отказ ОТК проверку завершает, и карточку снова видят все."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import waiting_cards
from vera_shared.room import task_queue, watchdog
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _card(db, *kinds: str, **fields) -> None:
    async with db() as s:
        s.add(RoomTaskRow(**{
            "room": "main", "task_id": "t1", "created_by": "dima", "status": "open", "fencing_token": 0,
            "paths": [], "project": "muai", "auto_pickup": True,
            "created_at": utc_naive_now() - timedelta(hours=1), **fields}))
        for kind in kinds:
            await record_event(s, room="main", task_id="t1", kind=kind, agent="claude-duet", data={})
        await s.commit()


async def _next(agent: str = "claude"):
    return await task_queue.next_task(room="main", agent=agent, project=None, session=None, account=None,
                                      lease_seconds=600)


@pytest.mark.parametrize(("kinds", "hidden"), [
    ((), False),
    (("qa_required",), False),
    (("qa_submitted",), False),
    (("review", "qa_submitted", "qa_passed"), True),
    (("qa_submitted", "qa_running", "qa_rejected"), False),
    (("review", "qa_submitted", "qa_rejected"), False),
    (("qa_submitted", "qa_rejected", "review"), True),
    (("qa_submitted", "qa_rejected", "qa_submitted"), False),
    (("qa_submitted", "qa_rejected", "qa_submitted", "qa_passed"), False),
    (("qa_submitted", "qa_passed", "qa_deployed"), False),
    (("review",), True),
    (("review", "claimed"), False),
])
async def test_only_a_manual_hand_in_hides_the_card(sqlite_db, kinds, hidden) -> None:
    await _card(sqlite_db, *kinds)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        assert await under_review(s, row) is hidden
        # тем же условием пользуется сигнал «никто не берёт»
        assert await waiting_cards._free(s, row, utc_naive_now()) is not hidden
    assert (await _next() is None) is hidden


@pytest.mark.parametrize(("verdict", "status"), [("qa_rejected", "open"), ("qa_passed", "open"), ("review", "in_progress")])
async def test_lost_holder_frees_the_card_unless_it_is_handed_in(sqlite_db, monkeypatch, verdict, status) -> None:
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    now = utc_naive_now()
    await _card(sqlite_db, "qa_submitted", verdict, status="in_progress", lease_holder="claude-duet",
                lease_until=now - timedelta(hours=1))
    await watchdog.check_task("main", "t1", now)
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "t1"))).status == status
