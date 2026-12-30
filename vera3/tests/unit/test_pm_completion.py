"""An executor's queue and checking the delivered result are two independent responsibilities."""
from datetime import timedelta

import pytest
from dashboard import pm_completion, pm_release_wait
from dashboard import pm_supervision as pm
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.janitor.prs import PrStatus
from vera_shared.room import task_progress, tasks
from vera_shared.room.attention import Attention
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MIN = timedelta(minutes=1)
KEY = "main", "completion"


async def _write(db, row, kind, data, text):
    """A record of the removed code review, as its service wrote them."""
    row.updated_at = utc_naive_now()
    return await record_event(db, room=row.room, task_id=row.task_id, kind=kind, agent="office-qa",
                              fencing_token=row.fencing_token, data=data, text=text, source_kind="service")


@pytest.fixture(autouse=True)
def pickup(monkeypatch):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setattr(pm_release_wait, "_checked_at", None)
    monkeypatch.setattr(pm.pm_waiting, "_quiet", {})


@pytest.mark.parametrize("paused", [False, True])
async def test_delivered_needs_acceptance_without_reassignment(sqlite_db, paused):
    await tasks.claim(room="main", task_id=KEY[1], agent="claude", lease_seconds=300)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        row.project = "muai"
        row.auto_pickup = True
        await _write(db, row, "qa_deployed", {"repo": "muai", "pr": 11, "project": "muai", "sha": "a"*40, "tree": "b"*40,
                                              "ci": 21, "merge": "c"*40, "deploy": 22, "http": 200}, "Прод")
    now = utc_naive_now() + 20*MIN
    if paused:
        await task_progress.set_state(room="main", task_id=KEY[1], agent="claude", fencing_token=1,
                                      state="paused", reason="pending external action")
        assert not await pm.reconcile_office(now)
        return
    assert await pm.reconcile_office(now) == [KEY[1]]
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        deadline = row.next_checkpoint_at
        assert row.responsible and deadline == now + 15*MIN
        assert row.next_action.startswith(pm_completion.ACCEPT)
        assert not await under_review(db, row) and row.status != "done"
    assert not await pm.reconcile_office(now + 180*MIN)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.next_checkpoint_at == deadline
        actions = list(await db.scalars(select(Event).where(Event.kind == "watchdog_action")))
        assert [e.data["stage"] for e in actions] == ["qa_deployed"]


@pytest.mark.parametrize("project", ["muai", "vera"])
@pytest.mark.parametrize("delay", [-10, 240])
async def test_passive_release_preserves_owner_goal(sqlite_db, monkeypatch, project, delay):
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id=KEY[1], created_by="office_dashboard", status="open",
                    project=project, auto_pickup=False, waiting_until=now+delay*MIN,
                    waiting_reason="Выпуск PR https://github.com/zapleoceo/muai/pull/10",
                    next_action="Проверьте результат запуска"))

    async def deployed(refs, **_):
        return dict.fromkeys(refs, PrStatus(True, True, "c"*40, "https://github.com/zapleoceo/muai/actions/runs/22"))

    monkeypatch.setattr(pm_release_wait, "pr_statuses", deployed)
    assert await pm.reconcile_office(now + MIN) == [KEY[1]]
    assert not await pm.reconcile_office(now + 2*MIN)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.next_action == "Проверьте результат запуска" and not row.auto_pickup
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action").order_by(Event.id.desc()))
        assert event.data["stage"] == "release_check"
        assert "обязательный CI" in event.text and "целевой SHA" in event.text
        assert "требуемой приёмкой" in event.text and "лишь наблюдение" in event.text
        assert row.next_checkpoint_at and row.responsible


@pytest.mark.parametrize("project,personal", [("muai", False), ("family", True)])
async def test_no_live_checkpoint_gets_a_review_but_no_new_lease(sqlite_db, project, personal):
    await tasks.claim(room="main", task_id=KEY[1], agent="claude", lease_seconds=3600)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        row.project, row.personal, row.next_checkpoint_at = project, personal, None
        lease = row.lease_until
    now = utc_naive_now()
    assert not await pm.reconcile_office(now + MIN)
    if personal:
        assert not await pm.reconcile_office(now + 16*MIN)
        return
    assert await pm.reconcile_office(now + 16*MIN) == [KEY[1]]
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.lease_until == lease and row.fencing_token == 1 and row.lease_holder == "claude"
        assert row.next_checkpoint_at is None
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action"))
        assert event.data["due"] and event.data["dispatcher"]


@pytest.mark.parametrize("kind", ["qa_rejected", "qa_deployed"])
async def test_old_verdict_never_turns_reopened_card_into_acceptance(sqlite_db, kind):
    await tasks.claim(room="main", task_id=KEY[1], agent="claude", lease_seconds=600)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        row.project, row.auto_pickup = "muai", True
        await _write(db, row, kind, {"project": "muai", "sha": "a"*40}, "old")
        await _write(db, row, "released", {"status": "open"}, "rework")
        row.status, row.lease_holder, row.lease_until = "open", None, None
    assert not await pm.reconcile_office(utc_naive_now() + 40*MIN)
    async with sqlite_db() as db:
        row = await db.get(Task, KEY)
        assert row.next_action is None and row.next_checkpoint_at is None


async def test_silent_checks_rotate_with_a_fixed_budget(sqlite_db, monkeypatch):
    now = utc_naive_now()
    calls = []

    async def silent(room, key, at, rules):
        calls.append(key)
        return False

    monkeypatch.setattr(pm, "_signal", silent)
    monkeypatch.setattr(pm, "_rounds", {})
    monkeypatch.setattr(pm, "_CHECK_LIMIT", 2)
    async with sqlite_db() as db:
        db.add_all(Task(room="main", task_id=key, created_by="office_dashboard", project="vera",
                        status="blocked", auto_pickup=False, updated_at=now-30*MIN) for key in ("a", "b", "c"))
    await pm.reconcile_office(now)
    assert calls == ["a", "b"]
    await pm.reconcile_office(now + MIN)
    assert calls[2:] == ["c", "a"]


@pytest.mark.parametrize("stage", ["qa_submitted", "qa_running", "qa_rejected", "qa_passed", "qa_deployed"])
async def test_github_never_overrides_the_current_review(stage):
    now = utc_naive_now()
    url = "https://github.com/zapleoceo/muai/pull/100"
    result = "выкладка подтверждена, ждёт приёмки"
    row = Task(room="main", task_id="other", project="muai", status="blocked", lease_holder="claude",
               fencing_token=2, waiting_reason=f"Выпуск PR {url}\nСверка GitHub: {result}")
    prior = {"stage": stage, "stage_at": now-MIN, "review_fence": 2,
             "release": ({"pr": url, "merge_sha": "a"*40, "deploy_run": "22", "stage": result}, now, 2)}
    pm_completion.supervise(row, Attention("waiting", "", now, None, None), prior)
    assert prior["stage"] == stage
