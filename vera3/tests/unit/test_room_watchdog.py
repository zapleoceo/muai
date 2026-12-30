"""Трекер задач, шаг 6: сторож (решения при подставном времени, дедупликация, состояние)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow, WatchdogStateRow
from vera_shared.office import delivered
from vera_shared.office.full_brief import save_step, whole_step
from vera_shared.office.pm_recovery import recover
from vera_shared.office.registry import enrollment
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room import messages, task_progress, task_queue, tasks, watchdog
from vera_shared.room.attention import Attention
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_task_actions import continue_by_owner
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.tasks import StaleLease
from vera_shared.room.watchdog_rules import MIN_LEASE, lease_length
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def kinds(task_id: str) -> list[str]:
    evs = await task_progress.history(room="main", task_id=task_id, since_id=None, limit=100)
    return [e["kind"] for e in evs]


async def row_of(task_id: str) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, ("main", task_id))


async def claimed(task_id: str) -> None:
    await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900)


async def test_expired_lease_without_progress_is_reopened_once(sqlite_db):
    await claimed("W1")
    late = utc_naive_now() + timedelta(hours=3)
    first = await watchdog.run_once(late)
    assert first["actions"] == [("main", "W1", "lease_expired"),
                                ("main", "W1", "watchdog_action")]
    r = await row_of("W1")
    assert (r.status, r.lease_holder, r.fencing_token) == ("open", None, 1)
    again = await watchdog.run_once(late + timedelta(minutes=1))
    assert again["actions"] == []
    assert (await kinds("W1")).count("lease_expired") == 1
    await tasks.update(room="main", task_id="W1", agent="claude", fencing_token=1, note="проснулся")
    r = await row_of("W1")
    assert (r.status, r.lease_holder, r.fencing_token) == ("in_progress", "claude", 1)
    # the journal opened the holding again, so the next silence is noticed again
    assert (await watchdog.run_once(late))["actions"] == [("main", "W1", "lease_expired"),
                                                          ("main", "W1", "watchdog_action")]
    await tasks.claim(room="main", task_id="W1", agent="codex", lease_seconds=900)
    with pytest.raises(StaleLease):
        await tasks.update(room="main", task_id="W1", agent="claude", fencing_token=1, note="поздно")


async def test_expired_lease_is_silent_until_recovery(sqlite_db):
    await claimed("W2")
    now = utc_naive_now()
    await tasks.update(room="main", task_id="W2", agent="claude", fencing_token=1,
                       note="делаю")
    late = now + timedelta(minutes=20)  # аренда (15 мин) вышла, прогресс свежий
    assert (await watchdog.run_once(late))["actions"] == []
    assert (await watchdog.run_once(late + timedelta(minutes=1)))["actions"] == []
    r = await row_of("W2")
    assert (r.status, r.lease_holder) == ("in_progress", "claude")
    assert (await kinds("W2")).count("lease_expired") == 0
    # позже порог 2x длины аренды пройден — тогда задача возвращается в open
    later = now + timedelta(hours=3)
    assert (await watchdog.run_once(later))["actions"] == [("main", "W2", "lease_expired"), ("main", "W2", "watchdog_action")]
    assert (await row_of("W2")).status == "open"


async def test_paused_and_done_tasks_are_untouched(sqlite_db):
    await claimed("P1")
    await task_progress.set_state(room="main", task_id="P1", agent="claude", fencing_token=1,
                                  state="paused", reason="обед")
    await claimed("D1")
    await tasks.release(room="main", task_id="D1", agent="claude", fencing_token=1,
                        status="done")
    out = await watchdog.run_once(utc_naive_now() + timedelta(days=2))
    assert out["actions"] == []
    assert (await row_of("P1")).lease_holder == "claude"
    assert "lease_expired" not in await kinds("P1")


async def test_run_writes_state_and_records_task_errors(sqlite_db, monkeypatch):
    await claimed("E1")
    now = utc_naive_now()
    await watchdog.run_once(now)
    async with get_session() as s:
        st = await s.get(WatchdogStateRow, "room")
    assert (st.last_run_at, st.last_error) == (now, None)

    async def boom(*a, **k):
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(watchdog, "check_task", boom)
    out = await watchdog.run_once(now + timedelta(minutes=1))
    assert "db is on fire" in out["error"]
    async with get_session() as s:
        st = await s.get(WatchdogStateRow, "room")
    assert st.last_run_at == now + timedelta(minutes=1) and "db is on fire" in st.last_error


async def test_lease_length_has_a_floor():
    now = utc_naive_now()
    assert lease_length(now + timedelta(seconds=60), now) == MIN_LEASE
    assert lease_length(now + timedelta(hours=1), now) == timedelta(hours=1)
    assert lease_length(now, None) == MIN_LEASE


async def set_row(task_id: str, **fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", task_id))
        for k, v in fields.items():
            setattr(row, k, v)


async def test_reclaim_after_old_progress_is_not_reopened(sqlite_db):
    now = utc_naive_now()
    await claimed("R1")
    await set_row("R1", last_progress_at=now - timedelta(hours=5),
                  lease_until=now - timedelta(hours=1))
    await tasks.claim(room="main", task_id="R1", agent="codex", lease_seconds=900)
    out = await watchdog.run_once(now + timedelta(minutes=20))
    assert out["actions"] == []
    assert (await row_of("R1")).lease_holder == "codex"


async def test_handoff_accept_with_old_progress_is_silent_until_recovery(sqlite_db):
    from vera_shared.room import handoff
    now = utc_naive_now()
    await claimed("R2")
    await set_row("R2", last_progress_at=now - timedelta(hours=5))
    await handoff.offer(room="main", task_id="R2", agent="claude", fencing_token=1,
                        to_agent="codex")
    await handoff.accept(room="main", task_id="R2", agent="codex")
    out = await watchdog.run_once(now + timedelta(minutes=20))
    assert out["actions"] == []
    assert (await row_of("R2")).status == "in_progress"


async def test_state_write_failure_is_logged(sqlite_db, monkeypatch, caplog):
    async def boom(*a, **k):
        raise RuntimeError("no disk")

    monkeypatch.setattr(watchdog, "write_state", boom)
    with caplog.at_level("WARNING"):
        await watchdog.run_once(utc_naive_now())
    assert "cannot write watchdog_state" in caplog.text and "no disk" in caplog.text


async def test_failing_task_is_logged_by_id(sqlite_db, monkeypatch, caplog):
    await claimed("L1")

    async def boom(*a, **k):
        raise RuntimeError("bad row")

    monkeypatch.setattr(watchdog, "check_task", boom)
    with caplog.at_level("WARNING"):
        await watchdog.run_once(utc_naive_now())
    assert "main/L1" in caplog.text and "bad row" in caplog.text


async def test_an_expired_task_is_reopened(sqlite_db):
    await claimed("W8")
    late = utc_naive_now() + timedelta(hours=3)
    await watchdog.run_once(late)
    r = await row_of("W8")
    assert (r.status, r.lease_holder, r.recovery_hold) == ("open", None, False)
    [notice] = await messages.history(room="main", task_id="W8", limit=10)
    assert notice["to"] is None and "claim" in notice["body"]


@pytest.mark.parametrize("receipt", ["service", "snapshot"])
async def test_expired_self_pickup_reopens_a_deployed_pr_only_for_verification(sqlite_db, monkeypatch, receipt):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    await claimed("deployed")
    await claimed("neighbor")
    late = utc_naive_now() + timedelta(hours=1)
    pr = "https://github.com/zapleoceo/muai/pull/1400"
    sha = "a" * 40
    merge = "b" * 40
    async with get_session() as db:
        for key in ("deployed", "neighbor"):
            row = await db.get(RoomTaskRow, ("main", key))
            row.project = "muai"
            row.next_action = "Исправить очередь."
            row.refs = [{"kind": "pr", "ref": pr}]
        row = await db.get(RoomTaskRow, ("main", "deployed"))
        row.last_progress_text = f"Правка опубликована в PR {pr} SHA {sha}"
        await record_event(db, room="main", task_id="deployed", kind="progress",
                           agent="claude", fencing_token=1, text=row.last_progress_text)
        if receipt == "service":
            await record_event(db, room="main", task_id="deployed", kind="watchdog_action",
                               agent="watchdog", fencing_token=1, source_kind=SERVICE,
                               data={"action": "pr_release_wait", "stage": delivered.DEPLOYED,
                                     "pr": pr, "merge_sha": merge, "deploy_run": 300})
        else:
            stamp = late - timedelta(seconds=1)
            db.add(Snapshot(repo="muai", number=1400, attempted=stamp, checked=stamp,
                            facts={"sha": sha, "state": "merged", "ci": "success", "release": "deployed",
                                   "merge_sha": merge, "tip": "c" * 40, "deploy_run": 300}))
    await watchdog.run_once(late)
    done = await row_of("deployed")
    neighbor = await row_of("neighbor")
    assert done.status == neighbor.status == "open"
    assert done.next_action.startswith(delivered.MARK)
    assert merge in done.next_action
    assert neighbor.next_action == "Исправить очередь."
    async with get_session() as db:
        assert (await delivered.delivery(db, done)).merge == merge


@pytest.mark.parametrize(("matched", "requeue", "later", "repo"), [
    (True, False, "owner", "muai"), (False, False, "owner", "muai"), (True, True, None, "muai"),
    (True, False, "revert", "AIbroker"),
])
async def test_auto_pickup_rechecks_an_exact_pr(sqlite_db, monkeypatch, matched, requeue, later, repo):
    project = repo.lower()
    monkeypatch.setenv("OFFICE_SELF_PICKUP", project)
    monkeypatch.setenv("OFFICE_JANITOR_REPOS", f"zapleoceo/{repo}")
    issued = await register_instance(principal="claude", label="fixture")
    await enrollment.office_hello("claude", issued["instance"], enrollment.HelloClaim(
        "claude-code", "fixture", None, (project,)))
    await claimed("repeat")
    pr = f"https://github.com/zapleoceo/{repo}/pull/1400"
    sha = "a" * 40
    now = utc_naive_now()
    original = "Цель: Исправить очередь.\n" + "Обычное задание. " * 130 + "\nКритерии: сохранить хвост."
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "repeat"))
        row.project = project
        row.auto_pickup = True
        row.responsible = "claude"
        await save_step(db, row, original)
        row.refs = [{"kind": "pr", "ref": pr}]
        row.last_progress_text = f"Правка опубликована в PR {pr} SHA {sha}"
        await record_event(db, room="main", task_id="repeat", kind="progress",
                           agent="claude", fencing_token=1, text=row.last_progress_text)
        if requeue:
            row.lease_until = now - timedelta(seconds=1)
            assert await recover(db, row, Attention("lease_expired", "", None, None, None),
                                 now, disconnected=True)
            assert (await whole_step(db, row.room, row.task_id, row.next_action)).startswith(delivered.CHECK)
        else:
            row.status, row.lease_holder, row.lease_until = "open", None, None
        db.add(Snapshot(repo=repo, number=1400, attempted=now, checked=now,
                        facts={"sha": sha if matched else "f" * 40, "state": "merged",
                               "release": "deployed", "merge_sha": "b" * 40, "deploy_run": 300}))
    taken = await task_queue.next_task(room="main", agent="claude", project=project,
                                      lease_seconds=900, session=None, account=None,
                                      instance=issued["instance"])
    assert taken["task_id"] == "repeat"
    async with get_session() as db:
        step = await whole_step(db, "main", "repeat", taken["next_action"])
    assert step.startswith(delivered.MARK if matched else delivered.CHECK)
    assert step.endswith(original)
    if not later:
        return
    stamp = utc_naive_now()
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "repeat"))
        row.lease_until = stamp - timedelta(seconds=1)
        if later == "revert":
            row.status = "open"
            snapshot = await db.get(Snapshot, (repo, 1400))
            snapshot.checked = stamp
            snapshot.attempted = stamp + timedelta(seconds=1)
            snapshot.facts = {**snapshot.facts, "revert_sha": "e" * 40}
        else:
            row.status = "blocked"
    if later == "owner":
        await continue_by_owner(room="main", task_id="repeat", reason="Вернуть в разработку.")
    taken = await task_queue.next_task(room="main", agent="claude", project=project,
                                      lease_seconds=900, session=None, account=None,
                                      instance=issued["instance"])
    assert taken["task_id"] == "repeat"
    async with get_session() as db:
        step = await whole_step(db, "main", "repeat", taken["next_action"])
    if later == "revert":
        assert step.startswith(delivered.CHECK)
        assert step.endswith(original)
    else:
        assert step == original


async def test_no_alerts_for_blocker_owner_or_external_wait(sqlite_db):
    for key in ("external", "owner", "blocked"):
        await claimed(key)
    now = utc_naive_now()
    await set_row("external", waiting_until=now + timedelta(hours=3))
    await set_row("owner", waiting_decision_owner="owner", waiting_until=now + timedelta(minutes=1))
    await set_row("blocked", status="blocked")
    assert not (await watchdog.run_once(now + timedelta(hours=2)))["actions"]
    assert not await messages.history(room="main", limit=10)


async def test_recovered_row_is_not_a_watchdog_candidate(sqlite_db):
    from vera_shared.room import recovery
    await claimed("W9")
    async with get_session() as s:
        (await s.get(RoomTaskRow, ("main", "W9"))).lease_until = utc_naive_now() \
            - timedelta(seconds=1)
    await recovery.recover(room="main", task_id="W9", expected_fencing_token=1,
                           stop_source="process_absent_observed", effects="none_known",
                           residual_risk_ack=True, run_ref="r")
    assert (await watchdog.run_once(utc_naive_now() + timedelta(hours=5)))["actions"] == []
    assert (await row_of("W9")).status == "in_progress"


@pytest.mark.parametrize("project", ["muai", "other"])
async def test_live_card_has_no_watchdog_events_for_thirty_minutes(sqlite_db, monkeypatch, project):
    from dashboard import pm_supervision
    from vera_shared.room import task_progress as progress_module

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    start = utc_naive_now()
    await tasks.claim(room="main", task_id="working", agent="claude", lease_seconds=3600)
    await set_row("working", project=project)
    for minute in range(31):
        now = start + timedelta(minutes=minute)
        monkeypatch.setattr(progress_module, "utc_naive_now", lambda now=now: now)
        if minute % 5 == 0:
            await task_progress.progress(room="main", task_id="working", agent="claude",
                                         fencing_token=1, result="Working", next_checkpoint_seconds=60)
        assert not (await watchdog.run_once(now))["actions"]
        assert not await pm_supervision._signal("main", "working", now)
    assert "watchdog_action" not in await kinds("working")
    assert "lease_expired" not in await kinds("working")
    assert not await messages.history(room="main", task_id="working", limit=100)
