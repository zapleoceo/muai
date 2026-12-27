"""Every mix of age, receipt, job, question and link that decides whether an input stays in the backlog."""
from __future__ import annotations

from datetime import datetime, timedelta
from itertools import product

from dashboard.console.inbox import recovery, recovery_query
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.runtime_rapid import recovery_links
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

RECEIPTS = (None, {"decision": "pending"}, {"decision": "pending", "task_id": "card"}, {"decision": "memory"},
            {"decision": "memory", "review": True}, {"decision": "memory", "dispatcher_reaction": "needs_owner"},
            {"decision": "memory", "review": True, "clarification": True},
            {"decision": "pending", "answer_unresolved": True}, {"decision": "memory", "answer_unresolved": True})
JOBS = (None, {"state": "queued"}, {"state": "queued", "due": "2100-01-01"}, {"state": "manual"}, {"state": "fallback"},
        {"state": "specialist", "due": "2100-01-01"}, {"state": "decided"}, {"state": "queued", "manual_review": True},
        {"state": "decided", "manual_review": True, "due": "2100-01-01"})
DAYS = (30, 5, 1, 0)  # before the window, inside the pause, after the cutoff, just received


async def seed() -> None:
    now = utc_naive_now()
    async with get_session() as db:
        db.add(Item(kind="inbox", id="config", body={"unified_since": jobs.stamp(now - timedelta(days=10))}))
        db.add(Item(kind="inbox", id="recovery", body={"since": jobs.stamp(now - timedelta(days=3))}))
        for n, (days, receipt, job, asked) in enumerate(product(DAYS, RECEIPTS, JOBS, (False, True)), 1):
            at = now - timedelta(days=days)
            db.add(Event(id=n, source="telegram", source_event_id=str(n), content_text="synthetic", occurred_at=at,
                         received_at=at, triage_status="done", project="personal"))
            for kind, body in ((repo.RECEIPT, receipt), (jobs.INPUT, job), ("inbox_clarification", {"status": "answered"} if asked else None)):
                if body is not None:
                    db.add(Item(kind=kind, id=str(n), body=body))


def wide(start: datetime, stop: datetime):
    """The candidates before they were narrowed: every receipt, every job and the whole window."""
    keys = select(recovery_query.item_event_id(Item).label("event_id")).where(Item.kind.in_((repo.RECEIPT, jobs.INPUT)))
    return keys.union(select(Event.id).where(Event.received_at >= start, Event.received_at < stop)).subquery()


async def pages(*, historical: bool = False) -> list[int]:
    found, before = [], 0
    while True:
        page = await recovery.backlog(before, historical=historical)
        found += [item["event_id"] for item in page["items"]]
        before = page["next"] or 0
        if not before:
            return found


async def check_same_selection(monkeypatch) -> list[int]:
    await seed()
    fresh = [await pages(), await pages(historical=True)]
    assert await recovery.unfinished_ids(10_000) == (set(fresh[0]), False)
    with monkeypatch.context() as patch:
        patch.setattr(recovery_query, "_candidates", wide)
        assert fresh == [await pages(), await pages(historical=True)]
    assert len(fresh[0]) > recovery.PAGE and fresh[0] == sorted(fresh[0], reverse=True)
    return fresh[0]


async def check_links(ids: list[int]) -> None:
    """A card holds its input by the key or by a reference, open or not. Another room does not count."""
    async with get_session() as db:
        for key, status, refs, room in (
                (f"vera-inbox-{ids[0]}", "cancelled", [], office_room()),
                ("by-text", "done", [{"kind": "event", "ref": str(ids[1])}], office_room()),
                ("by-number", "open", ["loose", {"kind": "pr", "ref": "1"}, {"kind": "event", "ref": ids[2]}], office_room()),
                ("other-kind", "open", [{"kind": "message", "ref": str(ids[3])}], office_room()),
                ("elsewhere", "open", [{"kind": "event", "ref": str(ids[4])}], "another")):
            db.add(Task(room=room, task_id=key, title=key, created_by="agent", status=status, refs=refs))
    async with get_session() as db:
        assert await recovery_links._linked_ids(db, set(ids[:5])) == set(ids[:3])
        assert [await recovery_links._linked(db, ident) for ident in ids[:5]] == [True, True, True, False, False]
        assert await recovery_links._linked_ids(db, set()) == set()
