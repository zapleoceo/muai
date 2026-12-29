"""Трекер задач, шаг 6: сторож (решения при подставном времени, дедупликация, состояние)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event as sa_event
from vera_shared.db import engine as engine_mod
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
from vera_shared.room.privacy import reading_as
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


async def test_expired_lease_with_recent_progress_is_escalated_not_reopened(sqlite_db):
    await claimed("W2")
    now = utc_naive_now()
    await tasks.update(room="main", task_id="W2", agent="claude", fencing_token=1,
                       note="делаю")
    late = now + timedelta(minutes=20)  # аренда (15 мин) вышла, прогресс свежий
    assert (await watchdog.run_once(late))["actions"] == [("main", "W2", "lease_expired")]
    assert (await watchdog.run_once(late + timedelta(minutes=1)))["actions"] == []
    r = await row_of("W2")
    assert (r.status, r.lease_holder) == ("in_progress", "claude")
    assert (await kinds("W2")).count("lease_expired") == 1
    # позже порог 2x длины аренды пройден — тогда задача возвращается в open
    later = now + timedelta(hours=3)
    assert (await watchdog.run_once(later))["actions"] == [("main", "W2", "watchdog_action")]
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


async def test_overdue_checkpoint_notifies_once_per_checkpoint(sqlite_db):
    await claimed("C1")
    await task_progress.progress(room="main", task_id="C1", agent="claude", fencing_token=1,
                                 result="старт", next_checkpoint_seconds=120)
    await tasks.update(room="main", task_id="C1", agent="claude", fencing_token=1,
                       extend_seconds=3600)
    late = utc_naive_now() + timedelta(minutes=13)
    assert (await watchdog.run_once(late))["actions"] == [("main", "C1", "watchdog_action")]
    assert (await watchdog.run_once(late + timedelta(minutes=1)))["actions"] == []
    items, _ = await messages.inbox(agent="claude", room="main", consumer="default",
                                    limit=10, since_id=None)
    assert len(items) == 1 and items[0]["from"] == "watchdog" and items[0]["task_id"] == "C1"
    assert (await kinds("C1")).count("watchdog_action") == 1
    # новый прогресс и новая просроченная точка — новое уведомление
    await task_progress.progress(room="main", task_id="C1", agent="claude", fencing_token=1,
                                 result="ещё", next_checkpoint_seconds=60)
    again = await watchdog.run_once(utc_naive_now() + timedelta(minutes=12))
    assert again["actions"] == [("main", "C1", "watchdog_action")]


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
    assert out["actions"] == [("main", "R1", "lease_expired")]
    assert (await row_of("R1")).lease_holder == "codex"


async def test_handoff_accept_with_old_progress_is_escalated_not_reopened(sqlite_db):
    from vera_shared.room import handoff
    now = utc_naive_now()
    await claimed("R2")
    await set_row("R2", last_progress_at=now - timedelta(hours=5))
    await handoff.offer(room="main", task_id="R2", agent="claude", fencing_token=1,
                        to_agent="codex")
    await handoff.accept(room="main", task_id="R2", agent="codex")
    out = await watchdog.run_once(now + timedelta(minutes=20))
    assert out["actions"] == [("main", "R2", "lease_expired")]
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


async def test_missing_checkpoint_heartbeat_and_ack_do_not_mask_silence(sqlite_db):
    await tasks.claim(room="main", task_id="idle", agent="dot", session="DOT", lease_seconds=3600)
    start = utc_naive_now()
    assert not (await watchdog.run_once(start + timedelta(minutes=24)))["actions"]
    await watchdog.run_once(start + timedelta(minutes=25))
    [ping] = await messages.history(room="main", task_id="idle", limit=10)
    assert ping["to"] == "dot" and "DOT" in ping["body"]
    await messages.post_message(room="main", task_id="idle", from_agent="dot", from_session="DOT",
                                message_id="ack", status="ack", in_reply_to=ping["message_id"], body="ok")
    await tasks.update(room="main", task_id="idle", agent="dot", fencing_token=1, extend_seconds=3600)
    assert not (await watchdog.run_once(start + timedelta(minutes=39)))["actions"]
    await watchdog.run_once(start + timedelta(minutes=40))
    assert not (await watchdog.run_once(start + timedelta(minutes=56)))["actions"]
    help_items, _ = await messages.inbox(agent="claude", room="main", consumer="test", limit=10)
    assert [(m["task_id"], m["from"], m["to"], m["status"]) for m in help_items if m["from"] == "watchdog"] == [
        ("idle", "watchdog", None, "request")]
    row = await row_of("idle")
    assert (row.lease_holder, row.holder_session, row.fencing_token) == ("dot", "DOT", 1)
    assert (await kinds("idle")).count("watchdog_action") == 2


async def test_progress_and_new_checkpoint_cancel_pending_escalation(sqlite_db):
    await tasks.claim(room="main", task_id="moving", agent="claude", lease_seconds=3600)
    start = utc_naive_now()
    await watchdog.run_once(start + timedelta(minutes=26))
    await task_progress.progress(room="main", task_id="moving", agent="claude", fencing_token=1,
                                 result="result", next_checkpoint_seconds=2700)
    assert not (await watchdog.run_once(start + timedelta(minutes=44)))["actions"]
    await watchdog.run_once(start + timedelta(minutes=56))
    rows = await messages.history(room="main", task_id="moving", limit=10)
    assert [m["to"] for m in rows] == ["claude", "claude"]


async def test_no_alerts_for_blocker_owner_or_external_wait(sqlite_db):
    for key in ("external", "owner", "blocked"):
        await claimed(key)
    now = utc_naive_now()
    await set_row("external", waiting_until=now + timedelta(hours=3))
    await set_row("owner", waiting_decision_owner="owner", waiting_until=now + timedelta(minutes=1))
    await set_row("blocked", status="blocked")
    assert not (await watchdog.run_once(now + timedelta(hours=2)))["actions"]
    assert not await messages.history(room="main", limit=10)


async def test_expired_lease_broadcast_once_then_fresh_claim(sqlite_db):
    await claimed("lost")
    now = utc_naive_now()
    await watchdog.run_once(now + timedelta(minutes=16))
    await watchdog.run_once(now + timedelta(minutes=17))
    [notice] = await messages.history(room="main", task_id="lost", limit=10)
    assert notice["to"] is None and "PM" in notice["body"]
    await set_row("lost", lease_until=now - timedelta(seconds=1))
    await tasks.claim(room="main", task_id="lost", agent="codex", lease_seconds=3600)
    await watchdog.run_once(now + timedelta(minutes=27))
    notices = await messages.history(room="main", task_id="lost", limit=10)
    assert [m["to"] for m in notices] == [None, "codex"]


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


async def held(task_id: str, session: str, agent: str = "claude", lease: int = 14_400, **fields) -> None:
    await tasks.claim(room="main", task_id=task_id, agent=agent, session=session, lease_seconds=lease)
    if fields:
        await set_row(task_id, **fields)


async def sent() -> list[dict]:
    return sorted(await messages.history(room="main", limit=50), key=lambda m: m["id"])


async def test_one_session_gets_one_message_with_all_its_cards(sqlite_db):
    for key in ("a1", "a2", "a3"):
        await held(key, "Panel")
    await held("b1", "Office")
    await held("c1", "Panel", agent="codex")
    late = utc_naive_now() + timedelta(minutes=26)
    out = await watchdog.run_once(late)
    assert sorted(out["actions"]) == [("main", key, "watchdog_action") for key in ("a1", "a2", "a3", "b1", "c1")]
    texts = {(m["to"], m["task_id"]): m["body"] for m in await sent()}
    assert set(texts) == {("claude", "a1"), ("claude", "b1"), ("codex", "c1")}
    listed = texts["claude", "a1"]
    assert "Panel" in listed and all(f"- {key}: 11 мин назад" in listed for key in ("a1", "a2", "a3"))
    assert "b1" not in listed and "c1" not in listed
    assert "Office" in texts["claude", "b1"] and "(b1)" in texts["claude", "b1"]
    for key in ("a1", "a2", "a3", "b1", "c1"):
        assert (await kinds(key)).count("watchdog_action") == 1
    assert (await watchdog.run_once(late + timedelta(minutes=1)))["actions"] == []
    assert len(await sent()) == 3


async def test_reminder_waits_ten_minutes_after_the_deadline(sqlite_db):
    now = utc_naive_now()
    await held("t", "Panel", next_checkpoint_at=now + timedelta(minutes=5))
    assert (await watchdog.run_once(now + timedelta(minutes=14)))["actions"] == []
    assert (await watchdog.run_once(now + timedelta(minutes=15)))["actions"] == [("main", "t", "watchdog_action")]


@pytest.fixture
def real_begin(sqlite_db):
    """The SQLite driver opens no transaction before a savepoint and commits with it. Postgres does not."""
    target = engine_mod._engine.sync_engine

    def begin(conn):
        conn.exec_driver_sql("BEGIN")

    sa_event.listen(target, "begin", begin)
    yield
    sa_event.remove(target, "begin", begin)


async def test_failed_reminder_of_one_session_is_repeated_and_does_not_stop_others(sqlite_db, real_begin, monkeypatch):
    for key, session in (("a1", "Panel"), ("a2", "Panel"), ("b1", "Office")):
        await held(key, session)
    send, late = watchdog.add_message, utc_naive_now() + timedelta(minutes=26)

    async def fail(s, **message):
        if "Panel" in message["body"]:
            raise RuntimeError("no luck")
        return await send(s, **message)

    with monkeypatch.context() as patch:
        patch.setattr(watchdog, "add_message", fail)
        out = await watchdog.run_once(late)
    assert out["actions"] == [("main", "b1", "watchdog_action")] and "no luck" in out["error"]
    assert "watchdog_action" not in await kinds("a1") + await kinds("a2")
    out = await watchdog.run_once(late + timedelta(minutes=1))
    assert [key for _, key, _ in out["actions"]] == ["a1", "a2"] and out["error"] is None
    assert [m["task_id"] for m in await sent()] == ["b1", "a1"]


async def test_card_changed_before_the_message_leaves_the_list(sqlite_db, monkeypatch):
    for key in ("a1", "a2"):
        await held(key, "Panel")
    late, remind = utc_naive_now() + timedelta(minutes=26), watchdog._remind_sessions

    async def after_progress(reminders, now):
        await task_progress.progress(room="main", task_id="a1", agent="claude", fencing_token=1, result="готово")
        await remind(reminders, now)
        return await remind(reminders, now)  # второй сторож с тем же списком

    monkeypatch.setattr(watchdog, "_remind_sessions", after_progress)
    assert (await watchdog.run_once(late))["actions"] == []
    [only] = await sent()
    assert only["task_id"] == "a2" and "a1" not in only["body"]


async def test_personal_card_does_not_hide_the_reminder_about_the_others(sqlite_db):
    for key in ("a1", "a2"):
        await held(key, "DOT", agent="dot")
    await held("a-private", "DOT", agent="dot", personal=True)
    await watchdog.run_once(utc_naive_now() + timedelta(minutes=26))
    with reading_as(False):
        [seen] = await sent()
    assert seen["task_id"] == "a1" and "a2" in seen["body"] and "a-private" not in seen["body"]
    [hidden] = [m for m in await sent() if m["id"] != seen["id"]]
    assert hidden["task_id"] == "a-private" and "a1" not in hidden["body"]


async def test_failed_card_does_not_take_the_reminder_from_its_session(sqlite_db, real_begin, monkeypatch):
    for key in ("a1", "a2", "a3"):
        await held(key, "Panel")
    record, late = watchdog.record_event, utc_naive_now() + timedelta(minutes=26)

    async def fail(s, **event):
        made = await record(s, **event)
        if event["task_id"] == "a2":
            raise RuntimeError("no luck")
        return made

    with monkeypatch.context() as patch:
        patch.setattr(watchdog, "record_event", fail)
        out = await watchdog.run_once(late)
    assert [key for _, key, _ in out["actions"]] == ["a1", "a3"] and "main/a2" in out["error"]
    [only] = await sent()
    assert "a1" in only["body"] and "a3" in only["body"] and "a2" not in only["body"]
    assert "watchdog_action" not in await kinds("a2")
    out = await watchdog.run_once(late + timedelta(minutes=1))
    assert out["actions"] == [("main", "a2", "watchdog_action")] and out["error"] is None


async def test_lease_end_is_not_moved_by_the_reminder_margin(sqlite_db):
    now = utc_naive_now()
    await held("t", "Panel", lease=1200)
    until = (await row_of("t")).lease_until
    assert (await watchdog.run_once(until - timedelta(seconds=1)))["actions"] == []
    assert (await watchdog.run_once(until + timedelta(seconds=1)))["actions"] == [("main", "t", "lease_expired")]
    assert (await row_of("t")).lease_until == until
    assert (await watchdog.run_once(now + timedelta(minutes=39)))["actions"] == []
    assert (await watchdog.run_once(now + timedelta(minutes=41)))["actions"] == [("main", "t", "watchdog_action")]
    assert (await row_of("t")).status == "open"
