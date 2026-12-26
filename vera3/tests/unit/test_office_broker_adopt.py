"""Новый цикл и прогоны прежнего: живой ведётся, испорченная строка и закрытая карточка такт не срывают."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_access_kit import prove_access
from office_e4_synthetic import router
from sqlalchemy import select, update
from test_office_broker_publication import _running, _task, env, opened  # noqa: F401
from test_office_broker_recovery import _next_executor
from test_office_broker_restart import CARD, _next_loop
from vera_shared.db.models_office_broker_runs import OfficeBrokerRunRow as Run
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch import live
from vera_shared.office.executors import broker_adopt
from vera_shared.office.executors.broker_check import CHECK_MAX
from vera_shared.office.executors.broker_run_store import led_by_another, save_check
from vera_shared.room.owner_task_actions import cancel_by_owner

pytestmark = pytest.mark.asyncio
BROKEN = [{"context": {"card": "text"}}, {"context": ["not", "an", "object"]},
          {"context": {"card": None, "pick": {"unknown": 1}}}, {"request": {"unknown": 1}}]


async def _runs(db) -> list[Run]:
    async with db() as s:
        return list(await s.scalars(select(Run).order_by(Run.run_id)))


async def _set(db, model, where, **values) -> None:
    async with db() as s:
        await s.execute(update(model).where(where).values(**values))
        await s.commit()


async def _second_card(db, broker) -> None:
    """Карточка t2 с прогоном 102 того же остановленного цикла."""
    async with db() as s:
        for model, changed in ((RoomTaskRow, {"task_id": "t2"}),
                               (Run, {"task_id": "t2", "key": "office:main:t2:1", "run_id": 102})):
            row = await s.scalar(select(model))
            columns = {c.key: getattr(row, c.key) for c in model.__table__.columns}
            if model is Run:
                changed["started_at"] = row.started_at + timedelta(seconds=1)
            s.add(model(**{**columns, **changed}))
        await s.commit()
    broker.queued[102], broker._seq[102] = [], 0


async def test_the_next_loop_leads_the_live_run_not_the_ended_one(sqlite_db, env) -> None:  # noqa: F811
    """Прогон 101 кончился ничем, под той же арендой поставлен 102, потом обычная выкладка."""
    ex, broker = await _running(sqlite_db)
    broker.emit(101, "run.failed", error_class="agent_error", message="m")
    ex.runs.clear()
    ex = await _next_executor(sqlite_db, broker)
    assert ex.runs[CARD].run_id == 102
    await ex.stop()
    ex = await _next_loop(broker)
    assert ex.runs[CARD].run_id == 102 and broker.cancelled == []


async def test_a_row_of_an_earlier_lease_is_not_another_loop(sqlite_db, env) -> None:  # noqa: F811
    """Карточка уже у этого цикла, а строку прогона ещё не переписали с прежнего держателя."""
    ex, _ = await _running(sqlite_db)
    run = ex.runs[CARD]
    await _set(sqlite_db, Run, Run.key == run.key, holder_instance="earlier", fencing=run.fencing - 1)
    assert not await led_by_another(ex.holder, run)
    await save_check(ex.holder, run, "submit: unavailable")
    await _set(sqlite_db, Run, Run.key == run.key, fencing=run.fencing + 1)
    assert await led_by_another(ex.holder, run)


@pytest.mark.parametrize("broken", BROKEN)
async def test_an_unreadable_row_returns_its_card_and_the_rest_go_on(
        sqlite_db, env, broken) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    await _second_card(sqlite_db, broker)
    await _set(sqlite_db, Run, Run.run_id == 101, **broken)
    ex = await _next_loop(broker)
    assert [run.run_id for run in ex.runs.values()] == [102] and broker.cancelled == []
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder) == ("open", None)
    assert "stored record of broker run 101 is not readable" in task.note
    first = (await _runs(sqlite_db))[0]
    assert (first.state, first.request, first.context) == ("unreadable", None, {})
    assert first.finished_at is not None


async def test_the_card_of_an_unreadable_row_finds_its_live_run(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    await _set(sqlite_db, Run, Run.run_id == 101, request={"unknown": 1})
    ex = await _next_loop(broker)
    assert ex.runs == {}
    assert await live.offer_due(router(), "main", "t1") == 1
    await prove_access(sqlite_db)
    await ex.tick()
    assert ex.runs[CARD].run_id == 101 and len(broker.submitted) == 1
    assert [(row.state, row.finished_at) for row in await _runs(sqlite_db)] == [("started", None)]


async def test_an_unreadable_request_does_not_stop_the_offer(sqlite_db, env) -> None:  # noqa: F811
    """Аренда кончилась раньше, чем строку подхватил новый цикл: её читает уже постановка."""
    _, broker = await _running(sqlite_db)
    await _set(sqlite_db, Run, Run.run_id == 101, request={"unknown": 1})
    ex = await _next_executor(sqlite_db, broker)
    assert ex.runs[CARD].run_id == 101 and len(broker.submitted) == 1


async def test_a_failed_take_over_does_not_stop_the_rest(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    await _second_card(sqlite_db, broker)
    real = broker_adopt.take_over

    async def flaky(who, key, previous):
        if key != "office:main:t2:1":
            raise RuntimeError("database is away")
        return await real(who, key, previous)

    with monkeypatch.context() as patched:
        patched.setattr(broker_adopt, "take_over", flaky)
        ex = await _next_loop(broker)
    assert [run.run_id for run in ex.runs.values()] == [102]
    ex._adopt_at = 0.0
    await ex.tick()
    assert sorted(run.run_id for run in ex.runs.values()) == [101, 102]


async def test_a_card_cancelled_between_two_loops_stops_its_run(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    await cancel_by_owner(room="main", task_id="t1", reason="не нужно")

    async def away(_run_id: int) -> None:
        raise RuntimeError("the Broker is away")

    cancel, broker.cancel = broker.cancel, away
    ex = await _next_loop(broker)
    assert [(row.state, row.context) for row in await _runs(sqlite_db)] == [("card_closed", {})]
    broker.cancel = cancel
    for _ in range(2):
        ex._adopt_at = 0.0
        await ex.tick()
    assert broker.cancelled == [101] and ex.runs == {}
    assert [row.state for row in await _runs(sqlite_db)] == ["cancel_sent"]


async def test_a_run_that_is_long_over_is_not_cancelled(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    await cancel_by_owner(room="main", task_id="t1", reason="не нужно")
    await broker_adopt.erase_ended()
    ended = (await _runs(sqlite_db))[0].finished_at - CHECK_MAX - timedelta(seconds=1)
    await _set(sqlite_db, Run, Run.run_id == 101, finished_at=ended)
    await _next_loop(broker)
    assert broker.cancelled == []
