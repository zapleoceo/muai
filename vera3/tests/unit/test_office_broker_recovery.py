"""Остановка, авария и отзыв доступа: законченный прогон не повторяется, второй не ставится,
PR не открывается без допуска или в чужой репозиторий, выпуск просят после освобождения."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update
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
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors import (
    broker_pr,
    broker_release,
    broker_runs,
    broker_stop,
    broker_submit,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_stop_settles_a_run_that_finished_unread(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _completed(sqlite_db)
    await ex.stop(cancel=True)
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
    await ex.stop(cancel=True)
    task = await _task(sqlite_db)
    assert task.status == "blocked" and f"ветка {BRANCH}, SHA {SHA}" in task.note
    await _not_rerun(sqlite_db, broker)


@pytest.mark.parametrize("unread", [False, True])
async def test_stop_without_a_seen_end_leaves_the_check_to_the_next(
        sqlite_db, env, monkeypatch, unread) -> None:  # noqa: F811
    monkeypatch.setattr(broker_stop, "STOP_WAIT_S", 0)
    ex, broker = await _running(sqlite_db)
    broker.ends_on_cancel = False
    broker.events_refusal = "unavailable" if unread else None
    await ex.stop(cancel=True)
    task = await _task(sqlite_db)
    assert task.status == "open" and "its end was not seen" in task.note


async def _reopen(db) -> None:
    """Штатный возврат: просроченную аренду снимает сторож, blocked — владелец («Продолжить»)."""
    from vera_shared.room import watchdog
    from vera_shared.room.owner_task_actions import continue_by_owner

    if (await _task(db)).status == "blocked":
        await continue_by_owner(room="main", task_id="t1", reason="Сверено")
    else:
        await watchdog.check_task("main", "t1", utc_naive_now() + timedelta(minutes=31))
    task = await _task(db)
    assert (task.status, task.lease_holder) == ("open", None)


async def _crash(db) -> None:
    async with db() as s:
        await s.execute(update(OfficeExecutorRow).values(status="offline"))
        await s.commit()


async def _edit(db, **values) -> None:
    async with db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "t1").values(**values))
        await s.commit()


async def _next_executor(db, broker):
    """Прежний процесс умер, карточку вернули штатно, её берёт новый экземпляр."""
    await _crash(db)
    await _reopen(db)
    return await _offer_to_new(db, broker)


async def _offer_to_new(db, broker, *, taken: str | None = None):
    """taken — какой проект один остался свободным между офером и accept."""
    from office_access_kit import prove_access
    from office_e4_synthetic import router
    from test_office_broker_executor import _executor
    from vera_shared.office.dispatch import live

    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    assert await live.offer_due(router(), "main", "t1") == 1
    await prove_access(db)
    if taken is not None:
        broker.projects = frozenset({taken})
    await ex.tick()
    return ex


@pytest.mark.parametrize("finished", [True, False])
async def test_crash_does_not_start_a_second_run(
        sqlite_db, env, opened, finished) -> None:  # noqa: F811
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
    broker.emit(101, "run.failed", error_class="adapter_error", message="m")
    ex = await _next_executor(sqlite_db, broker)
    assert len(broker.submitted) == 2 and ex.runs[("main", "t1")].run_id == 102


@pytest.mark.parametrize(("code", "reason"), [
    ("workspace_lost", "returned_run_lost"), ("workspace_disk_full", "returned_host_fault"),
    ("quota_exhausted", "returned_quota"),
])
async def test_server_fault_of_a_dead_earlier_run_is_counted_and_pauses(
        sqlite_db, env, code, reason) -> None:  # noqa: F811
    _, broker = await _running(sqlite_db)
    broker.emit(101, "run.failed", error_class=code, message="m")
    ex = await _next_executor(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, ex.runs) == ("open", None, {})
    assert len(broker.submitted) == 1 and ex._claimed == frozenset()
    async with sqlite_db() as s:
        reasons = list(await s.scalars(select(OfficeOfferRow.reason).order_by(
            OfficeOfferRow.offer_epoch)))
    assert reasons == [None, reason]


async def test_unreadable_earlier_run_starts_nothing(sqlite_db, env) -> None:  # noqa: F811
    _, broker = await _running(sqlite_db)
    broker.events_refusal = "unavailable"
    ex = await _next_executor(sqlite_db, broker)
    assert (await _task(sqlite_db)).status == "in_progress"
    assert len(broker.submitted) == 1 and ex.runs[("main", "t1")].run_id == 101
    broker.events_refusal = None  # Брокер ответил: доводится тот же прогон
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    assert (await _task(sqlite_db)).status == "blocked" and len(broker.submitted) == 1


@pytest.mark.parametrize("cause", ["policy", "project"])
async def test_live_run_is_found_before_other_checks(
        sqlite_db, env, monkeypatch, cause) -> None:  # noqa: F811
    _, broker = await _running(sqlite_db)
    if cause == "policy":
        async def broken(*_):
            raise AssertionError("rules are not needed to adopt a run")

        monkeypatch.setattr(broker_submit, "load_policy", broken)
    else:  # проект занят самим прежним прогоном, свободен только другой
        monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office,Sim")
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    ex = await _offer_to_new(sqlite_db, broker, taken="sim" if cause == "project" else None)
    assert (len(broker.submitted), ex.runs[("main", "t1")].run_id) == (1, 101)
    assert (await _task(sqlite_db)).lease_holder == PRINCIPAL


@pytest.mark.parametrize("created", [True, False])
async def test_unclear_submission_keeps_its_key_after_reopening(
        sqlite_db, env, created) -> None:  # noqa: F811
    from test_office_broker_executor import FakeBroker, _offered, _ready

    broker = FakeBroker()
    broker.lose_answer, broker.refuse_submit = created, None if created else "unavailable"
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    assert (await _task(sqlite_db)).status == "in_progress"
    broker.lose_answer, broker.refuse_submit = False, None
    ex = await _next_executor(sqlite_db, broker)
    (req,) = broker.submitted
    assert req.idempotency_key == "office:main:t1:1" and ex.runs[("main", "t1")].run_id == 101
    assert "checkpoint" not in req.prompt


async def test_unclear_submission_of_an_edited_card_never_adopts_the_run(
        sqlite_db, env) -> None:  # noqa: F811
    from test_office_broker_executor import FakeBroker, _offered, _ready

    broker = FakeBroker()
    broker.lose_answer = True
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.lose_answer = False
    await _edit(sqlite_db, next_action="Другое задание")
    ex = await _next_executor(sqlite_db, broker)
    run = ex.runs[("main", "t1")]
    assert (run.run_id, run.stale, len(broker.submitted)) == (101, "card_changed", 1)
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, ex.runs) == ("open", {}) and "run 101 (completed) not adopted" in task.note


async def test_definite_refusal_frees_the_card_for_everyone(sqlite_db, env) -> None:  # noqa: F811
    from test_office_broker_executor import FakeBroker, _offered, _ready
    from vera_shared.office.executors.broker_marks import unresolved

    broker = FakeBroker()
    broker.refuse_submit = "no_repo"
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        assert not await unresolved(s, "main", "t1")
    assert (await _task(sqlite_db)).status == "open"


@pytest.mark.parametrize(("change", "line"), [
    ("text", "the card was changed since"),
    ("holder", "the card was taken by another holder since"),
])
async def test_finished_run_of_a_changed_card_is_named_but_not_adopted(
        sqlite_db, env, opened, monkeypatch, change, line) -> None:  # noqa: F811
    from vera_shared.room import claim_gate, tasks

    async def before_the_gate(*_) -> None:  # захват, сделанный до появления этой проверки
        return None

    _, broker = await _completed(sqlite_db)
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    if change == "text":
        await _edit(sqlite_db, note="Теперь иначе")
    else:
        with monkeypatch.context() as patched:
            patched.setattr(claim_gate, "open_mark", before_the_gate)
            taken = await tasks.claim(room="main", task_id="t1", agent="claude",
                                      lease_seconds=600)
        await tasks.release(room="main", task_id="t1", agent="claude", status="open",
                            fencing_token=taken["fencing_token"])
    ex = await _offer_to_new(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert (task.status, ex.runs, opened, len(broker.submitted)) == ("open", {}, [], 1)
    assert "101" in task.note and BRANCH in task.note and line in task.note
    await _next_executor(sqlite_db, broker)  # дальше — новый прогон
    assert len(broker.submitted) == 2


async def test_card_with_a_live_run_is_not_given_to_an_ordinary_executor(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import accept_offer, ready_executor, router
    from vera_shared.office.dispatch import live
    from vera_shared.office.ports.executor import OfferLost

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,claude:primary")
    await _running(sqlite_db)
    await _grant(PRINCIPAL, "claude")
    handle = await ready_executor()
    await _crash(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).where(
            OfficeExecutorRow.principal == "claude").values(status="ready"))
        await s.commit()
    await _reopen(sqlite_db)
    assert await live.offer_due(router(), "main", "t1") == 0

    async def resolved(*_) -> bool:
        return False

    with monkeypatch.context() as patched:  # офер выдан до того, как след стал виден
        patched.setattr(live, "unresolved", resolved)
        assert await live.offer_due(router(), "main", "t1") == 1
    async with sqlite_db() as s:
        offer = await s.scalar(select(OfficeOfferRow).where(OfficeOfferRow.state == "sent"))
    with pytest.raises(OfferLost, match="unresolved"):
        await accept_offer(handle, offer)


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


@pytest.mark.parametrize(("used", "stopped"), [("someone/else", True), ("ZapleoCeo/MuAI", False)])
async def test_run_repository_is_compared_with_the_pr_target_without_an_owner_record(
        sqlite_db, env, monkeypatch, used, stopped) -> None:  # noqa: F811
    from test_office_broker_executor import FakeBroker, _offered, _ready

    monkeypatch.setenv(broker_pr.REPOS_ENV, "office=zapleoceo/muai")
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "workspace.ready", project_key="office", repo=used, head_sha="a" * 40,
                branch="main")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status == "blocked", broker.cancelled == [101], ex.runs == {}) == (stopped,) * 3
    assert ("не совпал с целью PR" in (task.note or "")) is stopped


async def test_registered_repository_matches_in_any_case(sqlite_db, env) -> None:  # noqa: F811
    ex, broker = await _running(sqlite_db)
    broker.emit(101, "workspace.ready", project_key="office", repo="ZapleoCeo/MuAI",
                head_sha="a" * 40, branch="main")
    await ex.pump()
    assert broker.cancelled == [] and ("main", "t1") in ex.runs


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
