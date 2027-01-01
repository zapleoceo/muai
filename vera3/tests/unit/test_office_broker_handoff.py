"""Ручная передача `room_task_handoff` серверному исполнителю: приём тем же CAS, ровно один раз,
или немедленный отказ с причиной. Карточки синтетические, Брокер — фейк, платных вызовов нет."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import select, update
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import handoff
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _handed_over(db) -> None:
    await open_task(db, "t1")
    async with db() as s:
        await s.execute(update(RoomTaskRow).values(
            status="in_progress", lease_holder="dot", fencing_token=1, auto_pickup=False,
            lease_until=utc_naive_now() + timedelta(minutes=15)))
        await s.commit()
    await handoff.offer(room="main", task_id="t1", agent="dot", fencing_token=1,
                        to_agent=PRINCIPAL)


async def _events(db, kind: str) -> list[tuple[str | None, dict]]:
    async with db() as s:
        rows = await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == kind).order_by(RoomTaskEventRow.id))
        return [(row.text, row.data or {}) for row in rows]


async def test_manual_offer_is_accepted_exactly_once(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_over(sqlite_db)
    await ex.tick()
    await ex.tick()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.lease_holder, task.fencing_token, task.pending_handoff_to) == (PRINCIPAL, 2, None)
    assert task.auto_pickup is True
    assert len(broker.submitted) == 1 and ex.runs[("main", "t1")].run_id == 101
    ((_, accepted),) = await _events(sqlite_db, "handoff_accept")
    assert (accepted["from"], accepted["via"]) == ("dot", "broker_handoff")


@pytest.mark.parametrize(("case", "reason"), [
    ("quota", "quota_reserve"),
    ("access", "project_access_required"),
    ("project_busy", "каталог проекта office занят"),
    ("no_slot", "нет свободного места"),
])
async def test_refused_offer_names_the_reason(sqlite_db, env, case, reason) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_over(sqlite_db)
    if case == "quota":
        window = {"window": "week", "percent_used": 96.0,
                  "resets_at": "2999-01-01T00:00:00+00:00"}
        async with sqlite_db() as s:
            await s.execute(update(OfficeExecutorRow).values(limits=[window]))
            await s.commit()
    elif case == "access":
        await set_project_grants(room="main", project="Office", principals=["broker-other"],
                                 changed_by="test", reason="другой исполнитель")
    elif case == "project_busy":
        broker.projects = frozenset({"sim"})
    else:
        broker.free = 0
    await ex.tick()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.lease_holder, task.fencing_token, task.pending_handoff_to) == ("dot", 1, None)
    assert task.auto_pickup is False and not broker.submitted
    text, data = (await _events(sqlite_db, "handoff_offer"))[-1]
    assert data["action"] == "decline" and reason in text
    async with sqlite_db() as s:
        told = await s.scalar(select(RoomMessageRow.body).where(
            RoomMessageRow.to_agent == "dot", RoomMessageRow.from_agent == PRINCIPAL))
    assert reason in told


async def test_cancelled_offer_is_not_taken(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _handed_over(sqlite_db)
    await handoff.cancel(room="main", task_id="t1", agent="dot", fencing_token=1)
    await ex.tick()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.lease_holder, task.fencing_token) == ("dot", 1) and not broker.submitted
