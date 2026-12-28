"""An automatic pickup cannot race PM's first pass. A direct decision stays a direct decision."""
from __future__ import annotations

import pytest
from dashboard.console import pm_brief_role, pm_first_pass
from test_pm_engine import BRIEF, drive
from test_pm_engine import broker as broker_fixture
from test_pm_first_pass import card
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatch.offers_repo import can_receive_offer
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_task_actions import continue_by_owner
from vera_shared.room.queue_checks import _still_eligible
from vera_shared.room.task_queue import next_task
from vera_shared.room.task_take import claim
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
broker = broker_fixture


def order(key, **kw):
    return card(key, **{"title": "Архитектура очереди", "next_action": None, **kw})


async def pick():
    return await next_task(room="main", agent="tester", project="muai", lease_seconds=300,
                           session=None, account=None)


@pytest.mark.parametrize(("source", "goal"), [
    ("title", "Брокер и Офис · единый пул подписок и ресурсов для всех агентов"),
    ("note", "Архитектура очереди"),
    ("next_action", "Общесистемная задача"),
    ("title", "Unified resource pool"),
])
async def test_auto_pickup_waits_for_a_real_pm_pass(broker, source, goal):
    broker.replies = [BRIEF]
    async with get_session() as db:
        row = order("first", **{"title": "Очередь", source: goal})
        db.add(row)
        await db.flush()
        now = utc_naive_now()
        assert not await can_receive_offer(db, row, now, "broker-codex")
        assert await check_new_lease(db, row, now, agent="pm", via="next") is None
    assert await pick() is None
    assert await pm_first_pass.start(utc_naive_now()) == ["first"]
    assert await pick() is None
    await pm_brief_role.intake()
    assert (await drive())["state"] == "done"
    async with get_session() as db:
        row = await db.get(Task, ("main", "first"))
        policy = (await db.get(Item, ("office_pm", "first"))).body
        assert policy["needs_architecture"] is True and policy["complexity"] == "complex"
        assert set(policy["models"]) == {"astra", "opus"}
        if source == "note":
            assert policy["goal"] == "Очередь"
        assert row.auto_pickup and await _still_eligible(db, row, utc_naive_now(), "tester")
    assert not await pm_first_pass.start(utc_naive_now())


async def test_architecture_does_not_hide_other_work_or_block_manual_claim(broker):
    async with get_session() as db:
        db.add_all([order("first", priority=1), card("other", priority=2)])
    assert (await pick())["task_id"] == "other"
    assert (await claim(room="main", task_id="first", agent="tester", lease_seconds=300))["task_id"] == "first"
    assert not await pm_first_pass.start(utc_naive_now())


@pytest.mark.parametrize(("flag", "value"), [("PM_ENGINE", "off"), ("PM_ENGINE", "drain"),
                                             ("OFFICE_AUTO_PICKUP", "0")])
async def test_inactive_admission_never_reserves_a_card(broker, monkeypatch, flag, value):
    monkeypatch.setenv(flag, value)
    async with get_session() as db:
        row = order("active")
        db.add(row)
        await db.flush()
        assert await _still_eligible(db, row, utc_naive_now(), "tester")
    assert not await pm_first_pass.start(utc_naive_now())


async def test_manual_assignment_returns_and_unrelated_projects_stay_outside_the_hold(broker):
    async with get_session() as db:
        rows = [order("owner", responsible=PM_WAITING_ASSIGNEE), order("named", responsible="engineer"),
                order("returned", fencing_token=2), order("continued", last_progress_at=utc_naive_now()),
                order("pm-return"), order("already-seen"), order("foreign", room="another"), order("other", project="travel", title="Проверить архитектуру"),
                order("addressed", responsible="engineer", auto_pickup=False)]
        db.add_all(rows)
        db.add(Event(room="main", task_id="owner", kind="metadata_updated", agent="owner", source_kind="human",
                     data={"before": {}, "after": {"responsible": PM_WAITING_ASSIGNEE}}))
        db.add(Event(room="main", task_id="pm-return", kind="watchdog_action", agent="pm",
                     data={"action": "pm_requeue"}))
        db.add(Item(kind="office_pm", id="already-seen", body={"state": "failed"}))
        await db.flush()
        for row in rows:
            assert await _still_eligible(db, row, utc_naive_now(), "tester", named=row.task_id == "addressed"), row.task_id
    assert not await pm_first_pass.start(utc_naive_now())


async def test_owner_continued_before_first_lease_bypasses_admission(broker):
    async with get_session() as db:
        db.add(order("resume", status="blocked", auto_pickup=False))
    await continue_by_owner(room="main", task_id="resume", reason="Работу продолжить")
    assert not await pm_first_pass.start(utc_naive_now())
    assert (await pick())["task_id"] == "resume"
