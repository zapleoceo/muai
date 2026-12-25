"""Перезапуск Пульта или Брокера посреди прогона: работа продолжается, второго прогона нет."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from test_office_broker_executor import FakeBroker, _executor, _offered, _ready
from test_office_broker_publication import (  # noqa: F401
    BRANCH,
    PR_URL,
    PRINCIPAL,
    SHA,
    _completed,
    _running,
    _task,
    env,
    opened,
)
from vera_shared.db.models_office_broker_runs import OfficeBrokerRunRow
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.executors import broker_check, broker_runs
from vera_shared.office.executors.broker_continue_lost import CONTINUE_LIMIT, RESUME
from vera_shared.office.executors.broker_faults import WHOLE
from vera_shared.office.executors.broker_run_store import (
    left_runs,
    load_pauses,
    take_over,
)
from vera_shared.room import attention

pytestmark = pytest.mark.asyncio
CARD = ("main", "t1")
SESSION = "1a6d5af1-e873-4594-95d7-ba705738d4c8"


async def _next_loop(broker):
    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    return ex


async def _rows(db) -> list[tuple]:
    r = OfficeBrokerRunRow
    async with db() as s:
        return [tuple(x) for x in await s.execute(
            select(r.key, r.run_id, r.state, r.finished_at.is_not(None)).order_by(r.key))]


async def _kinds(db, kind: str) -> int:
    ev = RoomTaskEventRow
    async with db() as s:
        return await s.scalar(select(func.count()).select_from(ev).where(ev.kind == kind))


async def _due(ex) -> None:
    ex.runs[CARD].next_check = None
    await ex.pump()


def _lost(broker, run_id: int = 101) -> None:
    """Как прогон карточки pult-r4-one-event-writer, оборванный выкладкой Брокера."""
    broker.emit(run_id, "run.started", capability="agent:claude")
    broker.emit(run_id, "workspace.ready", project_key="office", head_sha="a" * 40, branch="main")
    broker.emit(run_id, "session.assigned", session_id=SESSION)
    broker.emit(run_id, "run.failed", error_class="worker_lost",
                message="the process running it stopped")


async def test_the_next_loop_leads_the_same_run(sqlite_db, env, opened) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    assert broker.cancelled == [] and (await _task(sqlite_db)).status == "in_progress"
    ex = await _next_loop(broker)
    assert ex.runs[CARD].run_id == 101
    broker.emit(101, "workspace.published", project_key="office", branch=BRANCH, head_sha=SHA, files=1)
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, len(broker.submitted), broker.cancelled) == ("blocked", 1, [])
    assert PR_URL in task.note and await _kinds(sqlite_db, "claimed") == 1


async def test_a_restart_while_the_pr_opens_ends_in_one_pr(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    async def interrupted(*_):
        raise asyncio.CancelledError

    ex, broker = await _completed(sqlite_db)
    with monkeypatch.context() as patched:
        patched.setattr(broker_runs, "open_pull_request", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await ex.pump()
    await ex.stop()
    ex = await _next_loop(broker)
    assert ex.runs == {} and len(opened) == len(broker.submitted) == 1
    assert PR_URL in (await _task(sqlite_db)).note


async def test_only_one_of_two_loops_takes_the_run(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    await ex.stop()
    one, two = _executor(broker), _executor(broker)
    await one.register()
    ((key, previous),) = await left_runs(PRINCIPAL, one.holder.instance_id)
    assert await take_over(one.holder, key, previous) is not None
    await two.register()
    assert await take_over(two.holder, key, previous) is None


async def test_a_run_cut_by_a_broker_restart_goes_on_in_the_same_session(
        sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    fencing, released = ex.runs[CARD].fencing, await _kinds(sqlite_db, "released")
    _lost(broker)
    await ex.pump()
    await ex.pump()
    first, second = broker.submitted
    assert second.idempotency_key == f"{first.idempotency_key}:again1"
    assert second.session_id == SESSION and second.prompt == RESUME + first.prompt
    assert (second.model, second.base_branch) == (first.model, first.base_branch)
    task = await _task(sqlite_db)
    assert (task.status, task.fencing_token) == ("in_progress", fencing)
    assert await _kinds(sqlite_db, "released") == released
    assert ex.runs[CARD].run_id == 102 and ex._faults.held(datetime.now(UTC)) == frozenset()
    assert [(row[1], row[3]) for row in await _rows(sqlite_db)] == [(101, True), (102, False)]


async def test_the_continuation_waits_for_the_broker_and_survives_a_restart(
        sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _lost(broker)
    await ex.pump()
    broker.refuse_submit = "unavailable"
    await ex.pump()
    assert (await _task(sqlite_db)).status == "in_progress" and len(broker.submitted) == 1
    await ex.stop()
    broker.refuse_submit = None
    ex = await _next_loop(broker)
    await _due(ex)
    assert len(broker.submitted) == 2 and broker.submitted[1].session_id == SESSION
    assert ex.runs[CARD].run_id == 102


async def test_a_refused_session_starts_over_with_the_same_key(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    _lost(broker)
    broker.keeps_sessions = False
    for _ in range(3):
        await ex.pump()
    assert broker.submitted[1].session_id is None and ex.runs[CARD].run_id == 102
    assert broker.submitted[1].idempotency_key.endswith(":again1")


async def test_a_card_that_always_loses_its_worker_goes_to_the_fault_count(
        sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    for number in range(CONTINUE_LIMIT + 1):
        _lost(broker, 101 + number)
        await ex.pump()
        if CARD in ex.runs:
            await ex.pump()
    assert len(broker.submitted) == CONTINUE_LIMIT + 1 and ex.runs == {}
    assert (await _task(sqlite_db)).status == "open"


async def test_pushed_work_of_a_lost_run_is_handed_in(sqlite_db, env, opened) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    broker.emit(101, "workspace.published", project_key="office", branch=BRANCH, head_sha=SHA, files=1)
    _lost(broker)
    await ex.pump()
    assert len(broker.submitted) == 1 and PR_URL in (await _task(sqlite_db)).note


async def test_a_lost_answer_is_checked_with_the_same_key(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.lose_answer = True
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    assert (await _task(sqlite_db)).status == "in_progress" and ex.runs[CARD].run_id == 0
    broker.lose_answer = False
    await _due(ex)
    assert len(broker.submitted) == 1 and ex.runs[CARD].run_id == 101


async def test_only_a_long_silence_blocks_the_card(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    broker.events_refusal = "unavailable"
    for _ in range(12):
        await _due(ex)
    assert (await _task(sqlite_db)).status == "in_progress"
    ex.runs[CARD].unclear_since -= broker_check.CHECK_MAX + timedelta(seconds=1)
    await _due(ex)
    task = await _task(sqlite_db)
    assert task.status == "blocked" and "did not confirm run 101 for 75 minutes" in task.note


async def test_pauses_survive_a_restart(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    broker.emit(101, "run.failed", error_class="workspace_disk_full", message="m")
    await ex.pump()
    assert WHOLE in await load_pauses(PRINCIPAL, ex.worker.account_id)
    await ex.stop()
    ex = await _next_loop(broker)
    assert WHOLE in ex._faults.held(datetime.now(UTC)) and ex._claimed == frozenset()


async def test_a_pull_request_waits_for_a_check_without_an_alarm(
        sqlite_db, env, opened) -> None:  # noqa: F811
    from dashboard.watchdog_blocked import dispatch_blocked
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.task_attention import attention_map
    from vera_shared.timeutil import utc_naive_now

    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(RoomTaskRow)))
        (seen,) = (await attention_map(s, rows, utc_naive_now())).values()
    assert (rows[0].status, seen.state, seen.label_ru) == ("blocked", "waiting", attention.IN_REVIEW)
    assert await dispatch_blocked(utc_naive_now() + timedelta(minutes=30)) == []
