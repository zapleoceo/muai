"""The problem drawer must not confuse an assignee with a blocker."""
from collections import Counter
from datetime import timedelta

import pytest
from dashboard.console.inbox.feed import _office
from dashboard.console.inbox.problem_details import _describe
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room import tasks
from vera_shared.room.messages import add_message
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _one(now):
    counts = Counter()
    from dashboard.console.project_filter import DisplayScope

    _, tasks_by_key = await _office(now, counts, {}, DisplayScope("", "", {}, {}),
                                    include_archive=True, link_messages=True)
    assert counts["stuck"] == sum(t["group"] == "stuck" for t in tasks_by_key.values())
    return tasks_by_key["example"]


async def test_block_note_survives_updates_and_owner_timer(sqlite_db):
    args = {"room": "main", "task_id": "example", "agent": "dot"}
    result = await tasks.claim(**args, session="developer", lease_seconds=1800)
    args["fencing_token"] = result["fencing_token"]
    await tasks.update(**args, status="blocked", note="Failed access check", responsible="team")
    now = utc_naive_now()
    row = await _one(now)
    info = row["problem"]
    assert info["actor"] == info["executor"] == "developer"
    assert row["responsible"] == "team" and info["reason"] == "Failed access check"
    assert info["event_id"] and info["at"].endswith("Z")
    await snooze_by_owner(room="main", task_id="example", reason="later", span=timedelta(hours=1))
    row = await _one(utc_naive_now())
    assert row["group"] == "waiting" and "problem" not in row


async def test_unaccepted_has_separate_sender_and_recipient(sqlite_db):
    args = {"room": "main", "task_id": "example", "agent": "vera"}
    result = await tasks.claim(**args, lease_seconds=1800)
    async with get_session() as db:
        await add_message(db, room="main", task_id="example", message_id="dispatch-example",
                          from_agent="vera", to_agent="dot", status="request", body="help")
    await tasks.release(**args, fencing_token=result["fencing_token"], status="blocked",
                        note="получатель не подтвердил получение")
    info = (await _one(utc_naive_now()))["problem"]
    assert info["unaccepted"] and info["actor"] == "vera" and info["executor"] == "dot"


async def test_no_blame_after_resume_or_expiry():
    now = utc_naive_now()
    events = [Event(kind="claimed", agent="dot", session="tn", id=5, at=now),
              Event(kind="unblocked", agent="dot", id=3, at=now),
              Event(kind="released", agent="a", text="old", data={"status": "blocked"}, id=2, at=now)]
    task = {"state": "lease_expired", "holder": None, "responsible": "another team"}
    info = _describe(task, now, events)
    assert info["actor"] is None and info["executor"] == "tn" and "old" not in info["reason"]
    info = _describe(dict(task, state="blocked"), None, events)
    assert info["actor"] is None and not info["event_id"] and "old" not in info["reason"]
