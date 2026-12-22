"""Остановка, авария и отзыв доступа: законченный прогон не повторяется, второй не ставится,
PR не открывается без допуска или в чужой репозиторий, выпуск просят после освобождения."""
from __future__ import annotations

import pytest
from test_office_broker_publication import (  # noqa: F401
    BRANCH,
    OWNER,
    PR_URL,
    PRINCIPAL,
    SHA,
    _completed,
    _ended,
    _grant,
    _not_rerun,
    _owner_online,
    _requests,
    _running,
    _task,
    env,
    opened,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors import (
    broker_adapter,
    broker_pr,
    broker_release,
    broker_runs,
    broker_submit,
)

pytestmark = pytest.mark.asyncio


async def test_stop_settles_a_run_that_finished_unread(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _completed(sqlite_db)
    await ex.stop()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, broker.cancelled) == ("blocked", None, [101])
    assert BRANCH in task.note and "completed" in task.note
    await _not_rerun(sqlite_db, broker)


async def test_cancel_during_the_push_keeps_the_branch(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    ex, broker = await _ended(sqlite_db, "", "workspace.publishing")
    await ex.pump()

    async def finishes_the_push(run_id: int) -> None:
        broker.emit(run_id, "workspace.published", project_key="office", branch=BRANCH,
                    head_sha=SHA, files=1)
        broker.emit(run_id, "run.cancelled")

    monkeypatch.setattr(broker, "cancel", finishes_the_push)
    await ex.stop()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and f"ветка {BRANCH}, SHA {SHA}" in task.note
    await _not_rerun(sqlite_db, broker)


@pytest.mark.parametrize("unread", [False, True])
async def test_stop_without_a_seen_end_blocks_the_card(
        sqlite_db, env, monkeypatch, unread) -> None:  # noqa: F811
    monkeypatch.setattr(broker_adapter, "STOP_WAIT_S", 0)
    ex, broker = await _running(sqlite_db)
    broker.ends_on_cancel = False
    broker.events_refusal = "unavailable" if unread else None
    await ex.stop()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and "its end was not seen" in task.note


async def _next_executor(db, broker):
    """Карточка снова open без освобождения (так её возвращает сторож), её берёт новый экземпляр."""
    from office_e4_synthetic import router
    from test_office_broker_executor import _executor
    from vera_shared.office.dispatch import live

    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        row.status, row.lease_holder, row.lease_until = "open", None, None
        await s.commit()
    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    return ex


@pytest.mark.parametrize("finished", [True, False])
async def test_crash_does_not_start_a_second_run(
        sqlite_db, env, opened, monkeypatch, finished) -> None:  # noqa: F811
    monkeypatch.setattr(broker_adapter, "STOP_WAIT_S", 0)
    _, broker = await (_completed(sqlite_db) if finished else _running(sqlite_db))
    broker.projects = frozenset({"office"})
    ex = await _next_executor(sqlite_db, broker)
    if not finished:
        assert ex.runs[("main", "t1")].run_id == 101
        broker.emit(101, "run.completed", final_text="done")
        await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, ex.runs, len(broker.submitted)) == ("blocked", {}, 1)
    assert [branch for branch, _, _ in opened] == ([BRANCH] if finished else [])


async def test_crash_before_the_run_number_was_stored_reuses_the_key(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    async def lost(*_) -> None:
        return None

    with monkeypatch.context() as patched:
        patched.setattr(broker_submit, "_started", lost)
        _, broker = await _running(sqlite_db)
    ex = await _next_executor(sqlite_db, broker)
    assert len(broker.submitted) == 1 and ex.runs[("main", "t1")].run_id == 101


async def test_dead_run_without_a_branch_allows_a_new_one(sqlite_db, env) -> None:  # noqa: F811
    _, broker = await _running(sqlite_db)
    broker.emit(101, "run.failed", error_class="worker_lost", message="m")
    ex = await _next_executor(sqlite_db, broker)
    assert len(broker.submitted) == 2 and ex.runs[("main", "t1")].run_id == 102


async def test_unreadable_earlier_run_starts_nothing(sqlite_db, env) -> None:  # noqa: F811
    _, broker = await _running(sqlite_db)
    broker.events_refusal = "unavailable"
    ex = await _next_executor(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert (task.status, ex.runs, len(broker.submitted)) == ("open", {}, 1)
    assert "no new run started" in task.note


async def test_card_reopened_by_a_person_gets_a_new_run(
        sqlite_db, env, opened) -> None:  # noqa: F811
    ex, broker = await _completed(sqlite_db)
    await ex.pump()
    assert (await _task(sqlite_db)).status == "blocked"
    await _next_executor(sqlite_db, broker)
    assert len(broker.submitted) == 2


async def test_no_pull_request_after_the_grant_is_revoked(
        sqlite_db, env, opened) -> None:  # noqa: F811
    ex, _ = await _completed(sqlite_db)
    await _grant(OWNER)
    await ex.pump()
    task = await _task(sqlite_db)
    assert opened == [] and task.status == "blocked"
    assert task.note.startswith("PR не открыт (допуск исполнителя к проекту отозван), ветка")


async def test_no_pull_request_without_the_owner_record(
        sqlite_db, env, opened) -> None:  # noqa: F811
    from vera_shared.office.registry.access_workspaces_service import revoke_workspace

    ex, _ = await _completed(sqlite_db)
    await revoke_workspace("aibroker-claude-office", by="owner", reason="тест")
    await ex.pump()
    assert opened == []
    assert "запись владельца о рабочей папке отозвана" in (await _task(sqlite_db)).note


@pytest.mark.parametrize(("ready", "target", "line"), [
    ({"project_key": "sim"}, "", "другого проекта"),
    ({"repo": "someone/else"}, "", "репозиторий прогона не совпал"),
    ({}, "office=someone/else", "репозиторий для PR не совпал"),
])
async def test_wrong_repository_stops_the_run(
        sqlite_db, env, opened, monkeypatch, ready, target, line) -> None:  # noqa: F811
    monkeypatch.setenv(broker_pr.REPOS_ENV, target)
    ex, broker = await _running(sqlite_db)
    broker.emit(101, "workspace.ready", **{"project_key": "office", "head_sha": "a" * 40,
                                           "branch": "main", **ready})
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, broker.cancelled, ex.runs, opened) == ("blocked", [101], {}, [])
    assert line in task.note


async def test_release_is_requested_only_for_a_free_card(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    await _owner_online(monkeypatch)
    seen: list[tuple] = []

    async def spy(**kw) -> bool:
        task = await _task(sqlite_db)
        seen.append((kw["owner"], task.status, task.lease_holder))
        return True

    monkeypatch.setattr(broker_runs, "request_release", spy)
    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    assert seen == [(OWNER, "blocked", None)]


async def test_failed_release_request_is_visible_on_the_card(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    async def broken(**_):
        raise RuntimeError("private detail")

    await _owner_online(monkeypatch)
    monkeypatch.setattr(broker_release, "post_message", broken)
    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    task = await _task(sqlite_db)
    assert task.note.startswith(f"Запрос на выпуск для {OWNER} не подтверждён. PR {PR_URL}")
    assert "private detail" not in task.note and ex.runs == {}


async def test_release_owner_without_project_access_is_named(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    await _owner_online(monkeypatch)
    ex, _ = await _completed(sqlite_db)
    await _grant(PRINCIPAL)
    await ex.pump()
    assert f"у {OWNER} нет допуска к проекту office" in (await _task(sqlite_db)).note
    assert await _requests(sqlite_db) == []


@pytest.mark.parametrize("ends", [True, False])
async def test_failing_report_keeps_the_outcome_and_the_lease(
        sqlite_db, env, opened, monkeypatch, ends) -> None:  # noqa: F811
    ex, broker = await (_completed(sqlite_db) if ends else _running(sqlite_db))
    if not ends:
        broker.emit(101, "run.started")

    async def broken(*_) -> None:
        raise ValueError("report")

    monkeypatch.setattr(broker_runs, "report", broken)
    monkeypatch.setattr(broker_runs, "EXTEND_EVERY_S", 0)
    before = (await _task(sqlite_db)).lease_until
    await ex.pump()
    task = await _task(sqlite_db)
    if ends:
        assert (task.status, ex.runs) == ("blocked", {}) and PR_URL in task.note
    else:
        assert task.lease_until > before and ex.runs[("main", "t1")].after_seq == 1
