from datetime import timedelta

import pytest
from dashboard.console import development_sla
from dashboard.console.inbox.marks import decision_samples
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_development_from_readiness_until_confirmed_acceptance(sqlite_db):
    now = utc_naive_now()
    room = office_room()

    def ago(seconds):
        return now - timedelta(seconds=seconds)

    def task(key, seconds=300, **kw):
        kw.setdefault("paths", ["src/app.py"])
        return Task(room=room, task_id=key, created_by="owner", created_at=ago(seconds), **kw)

    def event(key, seconds, kind="claimed", session="Acer_dev", **data):
        return Event(room=room, task_id=key, at=ago(seconds), agent="dot",
                     session=session, kind=kind, data=data)

    async with sqlite_db() as db:
        db.add_all([
            task("unfinished", paths=[]), task("blocked", depends_on=["unfinished"]),
            task("old", 90_000, status="done", updated_at=ago(1)), event("old", 80, "done"),
            task("dep", depends_on=["old"]), event("dep", 20, "offer_accepted"),
            task("owner"), event("owner", 280, "paused", by="owner"),
            event("owner", 270, "waiting", decision_owner="owner"),
            event("owner", 150, "resumed", by="owner"), event("owner", 50, "wait_resolved"),
            event("owner", 10, "handoff_accept"),
            task("pm_done", status="done"), event("pm_done", 285, session="PM_Astra_Acer", role="pm"),
            event("pm_done", 20, "done", session="PM_Astra_Acer"),
            task("miss"), event("miss", 299, session="Acer_PM", role="pm"), event("miss", 239),
            task("new", 59), task("plain", paths=[], title="developer"),
            task("pr", paths=[], refs=[{"kind": "url", "ref": "https://github.com/org/repo/pull/123"}]),
            event("pr", 299, session="Acer_dispatcher", role="dispatcher"),
        ])
        await db.flush()
        report = await development_sla.report(db, ago(86400), now)
        assert report.model_dump() == {"target_s": 60, "total": 5, "within": 2, "pending_late": 1,
                                       "closed_unconfirmed": 1, "share_pct": 40}


@pytest.mark.asyncio
async def test_developer_acceptance_ignores_session_name(sqlite_db):
    now = utc_naive_now()
    session = "Asus_PM_102172_20261229"
    async with sqlite_db() as db:
        for key, role in (("explicit", "developer"), ("legacy", None), ("manager", "pm")):
            identity = {"room": office_room(), "task_id": key}
            lease = dict(identity, agent="dot", session=session if role != "pm" else "Dev", fencing_token=1)
            db.add(Task(**identity, created_by="owner", created_at=now - timedelta(minutes=5), status="done",
                        refs=[{"kind": "url", "ref": "https://github.com/org/repo/pull/123"}]))
            db.add(Event(**lease, kind="claimed", at=now - timedelta(minutes=4, seconds=50),
                         data={"role": role} if role else {}))
            if role != "pm":
                db.add(Event(**lease, kind="qa_submitted", at=now - timedelta(minutes=1),
                             data={"developer": "dot", "repo": "muai", "pr": 123, "sha": "a" * 40}))
        await db.flush()
        report = await development_sla.report(db, now - timedelta(days=1), now)
        assert (report.total, report.within, report.closed_unconfirmed) == (3, 2, 1)


@pytest.mark.asyncio
async def test_decision_window_counts_late_pending_and_respects_receipt(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for i, age in enumerate([61, 60, 90_000, 61]):
            db.add(InboxItemRow(source_kind="event", source_ref=str(i),
                                received_at=now - timedelta(seconds=age),
                                decided_at=now if i == 2 else None,
                                status="closed" if i == 3 else "new"))
        await db.flush()
        samples = await decision_samples(db, now - timedelta(days=1), now)
        assert [row[1:] for row in samples] == [(None, False)]
