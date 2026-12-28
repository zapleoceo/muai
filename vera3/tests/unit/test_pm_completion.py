"""An executor's queue and checking the delivered result are two independent responsibilities."""
from datetime import timedelta

import pytest
from dashboard import pm_completion, pm_release_wait
from dashboard import pm_supervision as pm
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.janitor.prs import PrStatus
from vera_shared.room import qa, qa_release, tasks
from vera_shared.room.review_guard import under_review
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MIN = timedelta(minutes=1)
KEY = "main", "completion"


@pytest.fixture(autouse=True)
def pickup(monkeypatch):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setattr(pm_release_wait, "_checked_at", None)
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})


async def test_delivered_needs_acceptance_without_reassignment(sqlite_db):
    await tasks.claim(room="main", task_id=KEY[1], agent="claude", lease_seconds=300)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        row.project = "muai"
        row.auto_pickup = True
        event = await qa._write(db, row, "qa_passed", {
            "repo": "muai", "pr": 11, "project": "muai", "sha": "a"*40, "tree": "b"*40, "ci": 21}, "PASS")
        await db.flush()
        revision = event.id
    await qa_release.delivery(*KEY, revision, "a"*40, "c"*40, "b"*40, 21, 22, 200)
    now = utc_naive_now() + 20*MIN
    assert await pm.reconcile_office(now) == [KEY[1]]
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        deadline = row.next_checkpoint_at
        assert row.responsible and deadline == now + 15*MIN
        assert row.next_action.startswith(pm_completion.ACCEPT)
        assert await under_review(db, row) and row.status != "done"
    assert not await pm.reconcile_office(now + 180*MIN)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.next_checkpoint_at == deadline
        actions = list(await db.scalars(select(Event).where(Event.kind == "watchdog_action")))
        assert [e.data["stage"] for e in actions] == ["qa_deployed"]


@pytest.mark.parametrize("project", ["muai", "vera"])
async def test_passive_release_preserves_owner_goal(sqlite_db, monkeypatch, project):
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id=KEY[1], created_by="office_dashboard", status="open",
                    project=project, auto_pickup=False, waiting_until=now-10*MIN,
                    waiting_reason="Выпуск PR https://github.com/zapleoceo/muai/pull/10",
                    next_action="Проверьте результат запуска"))

    async def deployed(refs, **_):
        return dict.fromkeys(refs, PrStatus(True, True, "c"*40, "https://github.com/zapleoceo/muai/actions/runs/22"))

    monkeypatch.setattr(pm_release_wait, "pr_statuses", deployed)
    assert await pm.reconcile_office(now + 20*MIN) == [KEY[1]]
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.next_action == "Проверьте результат запуска" and not row.auto_pickup
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action").order_by(Event.id.desc()))
        assert event.data["stage"] == "release_check"
        assert row.next_checkpoint_at and row.responsible


async def test_no_live_checkpoint_gets_a_review_but_no_new_lease(sqlite_db):
    await tasks.claim(room="main", task_id=KEY[1], agent="claude", lease_seconds=3600)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        row.project, row.next_checkpoint_at = "muai", None
        lease = row.lease_until
    now = utc_naive_now()
    assert not await pm.reconcile_office(now + MIN)
    assert await pm.reconcile_office(now + 16*MIN) == [KEY[1]]
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.lease_until == lease and row.fencing_token == 1 and row.lease_holder == "claude"
        assert row.next_checkpoint_at is None
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action"))
        assert event.data["due"] and event.data["dispatcher"]
