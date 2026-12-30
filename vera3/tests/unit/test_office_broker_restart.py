"""Перезапуск Пульта или Брокера посреди прогона: работа продолжается, второго прогона нет."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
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
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors import (
    broker_adopt,
    broker_check,
    broker_journal,
    broker_lease,
    broker_runs,
)
from vera_shared.office.executors.broker_continue_lost import CONTINUE_LIMIT, RESUME
from vera_shared.office.executors.broker_faults import WHOLE
from vera_shared.office.executors.broker_repo import OfferedTask, open_submission
from vera_shared.office.executors.broker_run_store import (
    erase_ended,
    left_runs,
    load_pauses,
    save_check,
    take_over,
)
from vera_shared.office.executors.broker_submit import submit_run
from vera_shared.room import attention, tasks
from vera_shared.room.task_errors import StaleLease
from vera_shared.timeutil import utc_naive_now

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


async def test_a_long_silence_closes_the_mark_and_requeues_the_card(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    broker.events_refusal = "unavailable"
    for _ in range(12):
        await _due(ex)
    assert (await _task(sqlite_db)).status == "in_progress"
    ex.runs[CARD].unclear_since -= broker_check.CHECK_MAX + timedelta(seconds=1)
    await _due(ex)
    task = await _task(sqlite_db)
    assert task.status == "open" and "did not confirm run 101 for 195 minutes" in task.note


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
    from vera_shared.room.task_attention import attention_map

    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(RoomTaskRow)))
        (seen,) = (await attention_map(s, rows, utc_naive_now())).values()
    assert (rows[0].status, seen.state, seen.label_ru) == ("blocked", "waiting", attention.IN_REVIEW)
    assert await dispatch_blocked(utc_naive_now() + timedelta(minutes=30)) == []


async def _private(db) -> list[tuple]:
    """Что осталось от текста карточки: (состояние, запрос, контекст)."""
    r = OfficeBrokerRunRow
    async with db() as s:
        return [tuple(x) for x in await s.execute(select(r.state, r.request, r.context).order_by(r.started_at))]


async def _submit_again(db, ex) -> tuple:
    async with db() as s:
        await s.execute(update(RoomTaskRow).values(status="open"))
        await s.commit()
    held = await tasks.claim(room="main", task_id="t1", agent=PRINCIPAL, instance=ex.holder.instance,
                             lease_seconds=900)
    row = await _task(db)
    task = OfferedTask("", 0, row.room, row.task_id, row.project, row.title, row.note, row.next_action)
    async with db() as s:
        prior = await open_submission(s, task)
    return await submit_run(ex.holder, ex.worker, ex._broker, task, held["fencing_token"], prior)


def _old_code(patched) -> None:
    """Код до миграции 148: журнал карточки тот же, про таблицу он не знает."""
    async def nothing(*_, **__) -> None:
        return None

    for module, names in ((broker_journal, ("keep_run", "close_left", "finish_run")),
                          (broker_lease, ("erase_ended",)), (broker_adopt, ("erase_ended",))):
        for name in names:
            patched.setattr(module, name, nothing)


async def test_a_rollback_and_a_new_release_do_not_stop_the_card(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    ex, broker = await _completed(sqlite_db)
    with monkeypatch.context() as patched:
        _old_code(patched)
        await ex.pump()
    assert [row[2:] for row in await _rows(sqlite_db)] == [("started", False)]
    result, run = await _submit_again(sqlite_db, ex)
    assert (result, run.run_id, len(broker.submitted)) == ("accepted", 102, 2)
    assert sorted((row[1], row[2], row[3]) for row in await _rows(sqlite_db)) == [
        (101, "settled", True), (102, "started", False)]


async def test_a_second_run_is_refused_aloud(sqlite_db, env, monkeypatch, caplog) -> None:  # noqa: F811
    """Прежний прогон и в журнале не закрыт: нового нет, а карточка возвращается с причиной."""
    ex, broker = await _running(sqlite_db)

    async def conflict(*_) -> None:
        raise StaleLease("'t1' already has the unfinished broker run k")

    async def nothing(*_) -> None:
        return None

    monkeypatch.setattr(broker_journal, "keep_run", nothing)
    broker.emit(101, "run.failed", error_class="agent_error", message="m")
    await ex.pump()
    monkeypatch.setattr(broker_journal, "close_left", conflict)
    assert await _submit_again(sqlite_db, ex) == ("lost", None)
    task = await _task(sqlite_db)
    assert (task.status, len(broker.submitted)) == ("open", 1)
    assert "already has the unfinished broker run k" in task.note and "no broker run for t1" in caplog.text


async def test_the_card_text_does_not_outlive_the_run(sqlite_db, env, opened) -> None:  # noqa: F811
    ex, _ = await _completed(sqlite_db)
    ((_, request, context),) = await _private(sqlite_db)
    assert request and context["card"]
    await ex.pump()
    assert await _private(sqlite_db) == [("settled", None, {})]


async def test_a_card_cancelled_in_the_middle_leaves_no_text(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(status="cancelled", lease_holder=None, lease_until=None))
        await s.commit()
    await erase_ended()
    assert await _private(sqlite_db) == [("card_closed", None, {})]
    await ex.pump()
    assert broker.cancelled == [101] and ex.runs == {}


async def test_an_unreleased_result_keeps_what_the_next_loop_needs(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    async def killed(*_, **__):
        raise asyncio.CancelledError

    ex, broker = await _completed(sqlite_db)
    with monkeypatch.context() as patched:
        patched.setattr(broker_runs, "release_run", killed)
        with pytest.raises(asyncio.CancelledError):
            await ex.pump()
    await erase_ended()
    ((state, _, context),) = await _private(sqlite_db)
    assert state == "settled" and context["card"]
    await ex.stop()
    await _next_loop(broker)
    assert (await _task(sqlite_db)).status == "blocked"
    assert await _private(sqlite_db) == [("settled", None, {})]


async def _left(db) -> tuple:
    ex, broker = await _running(db)
    await ex.stop()
    following = _executor(broker)
    await following.register()
    ((key, previous),) = await left_runs(PRINCIPAL, following.holder.instance_id)
    return ex, following, key, previous


async def test_a_loop_that_came_back_keeps_its_run(sqlite_db, env) -> None:  # noqa: F811
    """Прежний экземпляр снова вышел на связь между left_runs и take_over."""
    _, following, key, previous = await _left(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == previous).values(
            status="ready", last_seen_at=utc_naive_now()))
        await s.commit()
    before = (await _task(sqlite_db)).fencing_token
    assert await take_over(following.holder, key, previous) is None
    task = await _task(sqlite_db)
    assert (task.fencing_token, task.holder_instance) == (before, previous)


async def test_a_revoked_grant_stops_the_take_over(sqlite_db, env) -> None:  # noqa: F811
    from test_office_broker_publication import _grant

    _, following, key, previous = await _left(sqlite_db)
    await _grant("claude-duet")
    assert await take_over(following.holder, key, previous) is None
    await _grant(PRINCIPAL)
    assert await take_over(following.holder, key, previous) is not None


async def test_the_old_loop_cannot_overwrite_a_check(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    run, holder = ex.runs[CARD], ex.holder
    await ex.stop()
    ex = await _next_loop(broker)
    before = await _private(sqlite_db)
    run.checks, run.card = 7, None
    with pytest.raises(StaleLease):
        await save_check(holder, run, "late")
    assert await _private(sqlite_db) == before
    async with sqlite_db() as s:
        assert await s.scalar(select(OfficeBrokerRunRow.checks)) == 0
    await save_check(ex.holder, ex.runs[CARD], None)


async def test_of_two_finished_runs_the_last_one_is_continued(sqlite_db, env) -> None:  # noqa: F811
    """Оба закончились под одной арендой, карточку не вернули: готовая ветка у последнего."""
    _, following, key, previous = await _left(sqlite_db)
    now = utc_naive_now()
    async with sqlite_db() as s:
        first = await s.get(OfficeBrokerRunRow, key)
        first.state, first.finished_at = "settled", now
        s.add(OfficeBrokerRunRow(
            key="again", room=first.room, task_id=first.task_id, principal=first.principal, run_id=102,
            holder_instance=first.holder_instance, fencing=first.fencing, state="settled", context=first.context,
            started_at=first.started_at + timedelta(minutes=1), updated_at=now, finished_at=now))
        await s.commit()
    assert await left_runs(PRINCIPAL, following.holder.instance_id) == [("again", previous)]
