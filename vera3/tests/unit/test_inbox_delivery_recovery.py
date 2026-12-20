"""Returned tasks must have one current delivery, without bypassing an owner or QA hold."""
from datetime import timedelta

import pytest
from dashboard.console import repo, stuck_view
from dashboard.console.inbox import delivery, delivery_recovery, feed, jobs
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def task(key, **kw):
    return RoomTaskRow(room="main", task_id=key, title="Проверка", created_by="dot", project="Office",
                       responsible="Acer_Inbox", auto_pickup=True, **kw)


def event(key, kind, **kw):
    return RoomTaskEventRow(room="main", task_id=key, kind=kind, **kw)


@pytest.mark.parametrize("state", [None, "protected", "accepted", "reassigned"])
async def test_reopens_only_one_delivery_and_escalates_to_dispatcher(sqlite_db, state):
    await configure()
    now = utc_naive_now()
    await add(sqlite_db, task("free"), event("free", "created", id=92), event("free", "claimed", agent="dot"))
    if state:
        await st.put(jobs.DELIVERY, "92", {"id": "92", "room": "main", "task": "free",
                                          "state": state, "attempt": 3, "sent_at": "old", "escalated_at": "old"})
    await delivery_recovery.recover_deliveries()
    ticket = await st.find(jobs.DELIVERY, "92")
    assert ticket["state"] == "queued" and ticket["due"] and "sent_at" not in ticket
    assert ticket["attempt"] == (6 if state else 3)
    await delivery_recovery.recover_deliveries()
    assert ticket == await st.find(jobs.DELIVERY, "92")
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "92"))
        row = await db.get(RoomTaskRow, ("main", "free"))
        await delivery._advance(db, item, row, now)
        assert item.body["state"] == "sent"
        await delivery._advance(db, item, row, now + delivery.ACK)
        await delivery._advance(db, item, row, now + 2 * delivery.ACK)
        messages = (await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id))).all()
        assert len(messages) == 2 and messages[-1].body.startswith(DISPATCHER)
        assert row.responsible == "Acer_Inbox" and not row.lease_holder
        row.status = "done"
        await delivery._advance(db, item, row, now + 3 * delivery.ACK)
        assert item.body["state"] == "done" and "due" not in item.body


async def test_recovery_protects_holds_and_rechecks_after_resume(sqlite_db):
    await configure()
    now = utc_naive_now()
    rows = [task("qa"), task("owner"), task("snooze"), task("hold", recovery_hold=True),
            task("wait", waiting_until=now + timedelta(minutes=5)), task("deps", depends_on=["missing"]),
            task("blocked", status="blocked"), task("final", status="done"), task("manual"), task("queued")]
    rows[-2].auto_pickup = False
    await add(sqlite_db, *rows, *(event(row.task_id, "created", id=i) for i, row in enumerate(rows, 1)),
              event("qa", "qa_submitted"), event("owner", "paused", agent="owner", data={"by": "owner"}),
              event("snooze", "watchdog_action", data={"action": "owner_snooze",
                    "until": (now + timedelta(minutes=3)).isoformat()}))
    existing = {"id": "10", "state": "queued", "fence": "other", "due": jobs.stamp(now)}
    await st.put(jobs.DELIVERY, "10", existing)
    await delivery_recovery.recover_deliveries()
    assert await st.find(jobs.DELIVERY, "10") == existing
    for i in range(1, 10):
        assert not await st.find(jobs.DELIVERY, str(i)), i
    await add(sqlite_db, event("owner", "resumed", agent="owner", data={"by": "owner"}))
    await delivery_recovery.recover_deliveries()
    assert (await st.find(jobs.DELIVERY, "2"))["state"] == "queued"


async def test_current_queue_and_first_acceptance_are_distinct(sqlite_db):
    now = utc_naive_now()
    past = now - timedelta(days=2)
    await add(sqlite_db, task("back"), event("back", "handoff_accept", agent="dot"),
              task("scheduled", waiting_until=now + timedelta(hours=1)),
              task("fresh"), event("fresh", "claimed", agent="vera"),
              task("owner", status="in_progress", lease_holder="dot", lease_until=past,
                   last_progress_at=past, waiting_until=past, waiting_decision_owner="owner",
                   waiting_reason="Нужно ваше решение"))
    data = await feed.inbox("", "unclaimed", "", "")
    assert data["counts"]["unclaimed"] == 2 and data["counts"]["waiting"] == 2 and not data["counts"]["stuck"]
    assert {m["task"]["task_id"]: bool(m["task"].get("returned")) for m in data["items"]} == {
        "fresh": False, "back": True}
    waiting = (await feed.inbox("", "waiting", "", ""))["items"]
    owner = next(m["task"] for m in waiting if m["task"]["task_id"] == "owner")
    assert owner["owner_signal"] == "question" and not owner["wait_elapsed"] and not owner["checkpoint"]
    assert (await stuck_view.stuck_view()).areas["all"].count == 0
    async with sqlite_db() as db:
        pairs = await repo.created_and_first_claim(db, past)
    assert sum(first is not None for _, first in pairs) == 1


async def test_paused_dispatcher_and_excluded_history_never_replay(sqlite_db, monkeypatch):
    await configure()
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "fast_paused": True})
    protected = task("excluded")
    protected.project = "SIM"
    await add(sqlite_db, protected, event("excluded", "created", id=1), task("free"),
              event("free", "created", id=2))
    monkeypatch.setattr(delivery_recovery, "PAGE", 1)
    assert await delivery_recovery.recover_deliveries("excluded") == "free"
    assert not await st.find(jobs.DELIVERY, "2")
    await st.put("inbox", "config", cfg)
    cursor = await delivery_recovery.recover_deliveries()
    assert cursor == "excluded" and not await st.find(jobs.DELIVERY, "1")
    assert await delivery_recovery.recover_deliveries(cursor) == "free"
    assert (await st.find(jobs.DELIVERY, "2"))["state"] == "queued"
