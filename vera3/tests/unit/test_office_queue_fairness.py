"""Keep processing unrelated work when the head of a queue cannot be processed."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_supervision as pm
from dashboard.console.inbox import delivery_recovery as dr
from dashboard.console.inbox import recovery
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from office_pm_helpers import listen
from sqlalchemy import select
from test_inbox_delivery_recovery import event as created
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure
from test_inbox_routing import here
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import jobs
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_bad_delivery_does_not_stop_page_or_cursor(sqlite_db, monkeypatch):
    monkeypatch.setattr(dr, "PAGE", 2)
    for key in ("a", "b", "c"):
        await add(sqlite_db, task(key), created(key, "created"))
    resume = AsyncMock(side_effect=[ValueError("bad"), True, True, True, True])
    monkeypatch.setattr(dr, "_resume", resume)
    cursor = await dr.recover_deliveries()
    assert cursor == "b"
    assert await dr.recover_deliveries(cursor) == ""
    await dr.recover_deliveries()
    assert [call.args[1] for call in resume.await_args_list] == ["a", "b", "c", "a", "b"]


@pytest.mark.parametrize("broken", [True, False])
async def test_a_full_pass_cannot_starve_later_tasks(sqlite_db, monkeypatch, broken):
    monkeypatch.setattr(pm, "_rounds", {})
    now = utc_naive_now()
    keys = [f"t{i:03}" for i in range(pm._AUTO_LIMIT + 1)]
    await add(sqlite_db, *(task(k, next_checkpoint_at=now - timedelta(minutes=5)) for k in keys))
    calls = []

    async def attempt(room, key, **kwargs):
        calls.append(key)
        if key == keys[-1]:
            return True
        if broken:
            raise ValueError("bad")
        return False

    monkeypatch.setattr(dr, "recheck_delivery", attempt)
    monkeypatch.setattr(pm, "_signal", AsyncMock(return_value=False))
    assert not await pm.reconcile_office(now)
    assert len(calls) == pm._AUTO_LIMIT
    assert await pm.reconcile_office(now + timedelta(minutes=1)) == [keys[-1]]
    assert calls[pm._AUTO_LIMIT] == keys[-1]


async def test_live_input_gap_visible_before_card_and_retry_is_unique(sqlite_db):
    await configure()
    now = utc_naive_now()
    old = now - timedelta(minutes=4)
    since = jobs.stamp(now - timedelta(hours=1))
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "since": since, "unified_since": since})
    await st.put("inbox", "recovery", {"since": since})
    await add(sqlite_db, event(1, received_at=old), event(2, received_at=now),
              event(3, received_at=old, source="slack"), event(4, received_at=old, status="hidden"),
              event(5, received_at=old, at=now - timedelta(days=9)), event(6, received_at=old),
              event(7, received_at=old), task("vera-inbox-7", status="done"))
    await st.put(jobs.INPUT, "6", {"state": "queued", "due": jobs.stamp(now)})
    page = await recovery.backlog()
    assert [r["event_id"] for r in page["items"]] == [1]
    assert "без задания" in page["items"][0]["reason"] and "private" not in str(page)
    assert not (await recovery.backlog(historical=True))["items"]
    assert await recovery.retry_one(1) == {"queued": True}
    for key in (1, 2, 3, 4, 5, 6, 7):
        with pytest.raises(HTTPException):
            await recovery.retry_one(key)
    assert not (await recovery.backlog())["items"]


@pytest.mark.parametrize("mode", ["available", "absent", "dependency", "owner", "expired", "live", "unknown"])
async def test_overdue_block_returns_to_the_queue_unless_held(sqlite_db, mode):
    now = utc_naive_now()
    key = "blocked-review"
    row = task(key, status="blocked", waiting_reason="private facts", waiting_until=now - timedelta(hours=2),
               next_checkpoint_at=now + timedelta(hours=1))
    row.project, row.auto_pickup = "Vera", False
    if mode in {"expired", "live", "unknown"}:
        row.lease_holder, row.holder_session, row.fencing_token = "claude", "Former", 7
        if mode != "unknown":
            row.lease_until = now + timedelta(hours=-1 if mode == "expired" else 1)
    if mode == "dependency":
        row.depends_on = ["not-done"]
    if mode == "owner":
        row.waiting_decision_owner = "owner"
    await add(sqlite_db, row, created(key, "watchdog_action", at=now - timedelta(minutes=5),
              data={"action": "pm_followup", "state": "blocked", "attempt": 6,
                    "due": (now + timedelta(hours=1)).isoformat()}))
    if mode != "absent":
        for name in ("FirstReview", "SecondReview"):
            await register_instance(principal="dot", label=name, session=name,
                                    client_info={"executor_model": "gpt-6.2-sol"})
            await listen(sqlite_db, name)
            ping = here(name)
            ping.message_id = name
            ping.created_at = now - timedelta(seconds=1)
            await add(sqlite_db, ping)
        await add(sqlite_db, Grant(room="main", project="muai", principals=["dot"],
                                  version=1, changed_by="owner", reason="test"))
    when = utc_naive_now()
    await pm.reconcile_office(when)
    await pm.reconcile_office(when + timedelta(seconds=10))
    async with sqlite_db() as db:
        current = await db.get(RoomTaskRow, ("main", key))
        messages = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == key)))
        reviews = [e.data for e in await db.scalars(select(RoomTaskEventRow)) if (e.data or {}).get("block_review")]
        assert not messages and "private facts" not in " ".join(m.body for m in messages)
        if mode in {"live", "unknown", "dependency"}:
            # A live or unproven holder and an unfinished dependency keep the block; nobody else is asked.
            assert current.status == "blocked" and current.waiting_reason == "private facts"
            assert not current.auto_pickup and current.responsible == "Acer_Inbox"
            assert len(reviews) == (1 if mode == "dependency" else 0)
            if mode == "dependency":
                assert not current.lease_holder and not reviews[0]["reviewer"]
            else:
                assert (current.lease_holder, current.holder_session, current.fencing_token) == ("claude", "Former", 7)
                assert current.lease_until == row.lease_until
        else:
            # The wait is over: the card is back in the queue without a reviewer or the owner.
            assert current.status == "open" and not current.lease_holder and not reviews
            assert current.waiting_until is None and current.waiting_reason is None
