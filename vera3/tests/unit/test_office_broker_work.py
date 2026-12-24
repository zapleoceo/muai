"""Границы работы прогона: из времени событий брокера, а не из времени записи в журнал."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    FakeBroker,
    _offered,
    _ready,
    env,
)
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.executors.broker_port import BrokerEvent
from vera_shared.office.executors.broker_run_state import ActiveRun

BASE = datetime(2026, 12, 23, 10, 0)


def _work(*events: tuple[str, float | None]) -> list[list[str]] | None:
    run = ActiveRun("main", "T", 1, 7)
    for seq, (kind, second) in enumerate(events, 1):
        event = BrokerEvent(seq, kind, {}, None if second is None else BASE + timedelta(seconds=second))
        run.note(event)
        run.note(event)  # повтор страницы ничего не меняет
    return run.work()


def _span(began: float, end: float) -> list[str]:
    return [(BASE + timedelta(seconds=s)).replace(tzinfo=UTC).isoformat() for s in (began, end)]


def test_only_both_recorded_ends_prove_the_work():
    assert _work(("run.started", 300), ("tool.call", 305), ("run.completed", 312)) == [_span(300, 312)]
    assert _work(("run.started", 300), ("run.failed", 301)) == [_span(300, 301)]
    for unproven in ([("run.started", 300)], [("run.completed", 312)], [("run.cancelled", 5)], [],
                     [("run.started", None), ("run.completed", 312)],
                     [("run.started", 300), ("run.completed", None)],
                     [("run.started", 300), ("run.completed", 299)],
                     # повторный старт без конца прежнего: когда прервалась работа, не записано
                     [("run.started", 300), ("run.started", 400), ("run.completed", 412)]):
        assert _work(*unproven) is None


def test_a_lost_worker_has_no_known_end():
    run = ActiveRun("main", "T", 1, 7)
    run.note(BrokerEvent(1, "run.started", {}, BASE))
    run.note(BrokerEvent(2, "run.failed", {"error_class": "worker_lost"}, BASE + timedelta(minutes=5)))
    assert run.work() is None


def test_a_quota_wait_splits_the_work():
    first = [("run.started", 0), ("run.waiting_quota", 60)]
    assert _work(*first) == [_span(0, 60)]
    assert _work(*first, ("run.started", 3600), ("run.completed", 3610)) == [_span(0, 60), _span(3600, 3610)]
    assert _work(*first, ("run.cancelled", 90)) == [_span(0, 60)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dated", [True, False])
async def test_the_settled_mark_keeps_the_broker_clock(sqlite_db, env, dated):  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex, "t-work")
    [run_id] = broker.queued
    broker.emit(run_id, "run.started")
    broker.emit(run_id, "run.completed", final_text="готово")
    if dated:
        began, end = broker.queued[run_id]
        broker.queued[run_id] = [replace(began, at=BASE), replace(end, at=BASE + timedelta(seconds=12))]
    await ex.pump()
    async with sqlite_db() as s:
        marks = [e.data["broker_run"] for e in await s.scalars(
            select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "t-work",
                                           RoomTaskEventRow.agent == PRINCIPAL).order_by(RoomTaskEventRow.id))
            if (e.data or {}).get("broker_run")]
    assert [m["state"] for m in marks] == ["submitting", "started", "settled"]
    assert marks[-1].get("work") == ([_span(0, 12)] if dated else None)
    assert not any("work" in m for m in marks[:-1])
