"""PM release checks describe a decision. They do not grant an executor lease."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from test_console_queue_cost import reads
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room.claim_refusals import note_refusal
from vera_shared.room.task_attention import attention_map

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 28, 15)
DUE = NOW + timedelta(minutes=15)
QA = {"project": "muai", "repo": "muai", "pr": 124, "sha": "a" * 40}


def case(key, *, stage="qa_deployed", fence=3, parked="coordinator", after=None, active=False, **fields):
    task = Task(room="main", task_id=key, project="muai", created_by="codex", status="in_progress",
                fencing_token=3, lease_holder="engineer", lease_until=DUE if active else NOW,
                next_action="Исходное ТЗ", responsible="Исполнитель")
    verdict = Event(room="main", task_id=key, kind=stage, data=QA, fencing_token=3)
    data = {"action": "pm_followup", "stage": stage, "parked": parked, "due": DUE.isoformat(), **fields}
    signal = Event(room="main", task_id=key, kind="watchdog_action", agent="watchdog",
                   source_kind="service", data=data, fencing_token=fence)
    result = [task, verdict, signal]
    if after:
        result.append(Event(room="main", task_id=key, kind=after, data=QA, fencing_token=3))
    return result


async def board(sqlite_db, now=NOW):
    async with sqlite_db() as db:
        tasks = list(await db.scalars(select(Task)))
        result = await attention_map(db, tasks, now, for_display=True)
        assert all(t.next_action == "Исходное ТЗ" and t.responsible == "Исполнитель" for t in tasks)
        return {key: a.board_action for (_, key), a in result.items()}


async def test_release_check_is_not_acceptance(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("offline") + case("gone", parked="nobody")
                   + case("advice", stage="qa_passed"))
    actions = await board(sqlite_db)
    for key, why in [("offline", "не на связи"), ("gone", "Нет доступных координаторов")]:
        assert actions[key]["role"] == "PM" and actions[key]["actor"] is None
        assert why in actions[key]["condition"] and "28.12 15:15 UTC" in actions[key]["condition"]
    assert actions["advice"]["role"] == "Разбор блокера"  # the lease ended, the advice changes nothing
    expired = (await board(sqlite_db, DUE))["offline"]
    assert expired["actor"] is None and "истёк" in expired["condition"]


async def test_newer_state_and_wrong_fence_hide_stale_advice(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("lease", active=True) + case("fence", fence=2) + case("bad", due="bad")
                   + case("revision", qa_revision=123456)
                   + case("progress", after="progress")
                   + case("deployed", after="qa_deployed") + case("replaced", after="watchdog_action"))
    actions = await board(sqlite_db)
    assert all(action["role"] == "Координатор выпуска" for action in actions.values())


async def test_followups_are_read_in_bulk(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("one"))
    with reads() as single:
        await board(sqlite_db)
    async with sqlite_db() as db:
        for i in range(24):
            db.add_all(case(f"extra-{i}"))
    with reads() as group:
        actions = await board(sqlite_db)
    assert len(actions) == 25 and all(a["role"] == "PM" for a in actions.values())
    assert group["queries"] == single["queries"]


async def test_fresh_pipeline_wins(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("pipeline"))
        db.add(Snapshot(repo="muai", number=124, checked=NOW, attempted=NOW,
                        facts={"sha": QA["sha"], "tip": "b" * 40, "state": "merged", "release": "running",
                               "deploy_run": 25, "deploy_activity": {"status": "in_progress", "updated_at": "today"}}))
    action = (await board(sqlite_db))["pipeline"]
    assert action["role"] == "CI/CD" and "25" in action["condition"]


async def test_git_refresh_does_not_hide_a_pending_release_check(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("waiting") + case("edited", after="metadata_updated"))
        db.add(Event(room="main", task_id="waiting", kind="metadata_updated", agent="office_dashboard",
                     source_kind="service", data={"action": "git_revision_changed"}))
    actions = await board(sqlite_db)
    assert actions["waiting"]["role"] == "PM"
    assert actions["edited"]["role"] == "Координатор выпуска"


async def test_a_refused_claim_does_not_hide_a_pending_release_check(sqlite_db):
    async with sqlite_db() as db:
        db.add_all(case("waiting"))
    before = await board(sqlite_db)
    await note_refusal(room="main", task_id="waiting", agent="dot", session=None, instance=None, reason="files_busy")
    async with sqlite_db() as db:
        kinds = list(await db.scalars(select(Event.data).where(Event.task_id == "waiting").order_by(Event.id)))
    assert kinds[-1]["action"] == "claim_refused"
    assert await board(sqlite_db) == before and before["waiting"]["role"] == "PM"


async def test_no_followup_query_for_finished_cards(sqlite_db):
    async with sqlite_db() as db:
        task, qa, signal = case("archived")
        task.status = "done"
        db.add_all([task, qa, signal])
    with reads() as archived:
        assert (await board(sqlite_db))["archived"] is None
    async with sqlite_db() as db:
        (await db.get(Task, ("main", "archived"))).status = "in_progress"
    with reads() as live:
        assert (await board(sqlite_db))["archived"]["role"] == "PM"
    assert live["queries"] == archived["queries"] + 1
