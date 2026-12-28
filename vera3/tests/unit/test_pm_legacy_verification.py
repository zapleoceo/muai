"""A missing legacy attempt can support one explicit read-only check, never a new verdict."""
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from test_post_release_verification import _card, _return
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room import qa
from vera_shared.room.qa_release import require_review
from vera_shared.room.review_guard import VERIFICATION_SLOT, under_review
from vera_shared.room.tasks import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _legacy(db, *, kind="qa_passed", proof=None, facts=None, stale=False):
    revision, stamp = await _card(db, kind=kind)
    async with db() as s:
        event = await s.get(Event, revision)
        original = {k: v for k, v in event.data.items() if k != "ci_attempt"}
        event.data = {**original, **(proof or {})}
        # Python compares True equal to the fixture's integer 1. Persist the exact JSON type.
        flag_modified(event, "data")
        snapshot = await s.get(Snapshot, ("muai", 123))
        snapshot.facts = {**snapshot.facts, "ci": "success", "ci_attempt": 1, "ci_run": original["ci"],
                          "landed_tree": original["tree"], **(facts or {})}
        if stale:
            snapshot.checked = snapshot.attempted = utc_naive_now() - timedelta(minutes=16)
            event.at = snapshot.checked - timedelta(minutes=1)
    return revision, stamp, original


async def test_only_dot_can_request_a_separate_check_with_snapshot_attempt(sqlite_db):
    revision, stamp, original = await _legacy(sqlite_db)
    with pytest.raises(TaskBusy, match="dot actor"):
        await _return(revision, stamp, agent="other")
    async with sqlite_db() as s:
        assert await under_review(s, await s.get(Task, ("main", "t1")))
    assert (await _return(revision, stamp))["changed"]
    async with sqlite_db() as s:
        row = await s.get(Task, ("main", "t1"))
        accepted = await qa.latest(s, row)
        assert (accepted.id, accepted.kind, accepted.data) == (revision, "qa_passed", original)
        marker = (await s.scalars(select(Event).where(Event.kind == "metadata_updated"))).one()
        proof = marker.data[VERIFICATION_SLOT]
        assert proof["qa_revision"] == str(revision)
        assert proof["ci_attempt"] == 1 and proof["ci_attempt_source"] == "deployed_snapshot"
        assert proof["ci_run"] == original["ci"] and proof["landed_tree"] == original["tree"]
        assert "Только фактическая проверка" in row.next_action
        assert not await under_review(s, row)
        with pytest.raises(TaskBusy):
            await require_review(s, row)
        stamp = row.updated_at.isoformat()
    with pytest.raises(TaskBusy, match="already requested"):
        await _return(revision, stamp)


@pytest.mark.parametrize("changes", [
    {"kind": "qa_deployed"}, {"kind": "qa_rejected"}, {"stale": True},
    {"proof": {"ci_attempt": None}}, {"proof": {"ci_attempt": True}},
    {"proof": {"ci_attempt": 0}}, {"proof": {"ci_attempt": "1"}},
    {"proof": {"ci_status": "failure"}}, {"proof": {"review": None}},
    {"facts": {"sha": "c" * 40}}, {"facts": {"release": "unverified"}},
    {"facts": {"landed_tree": "b" * 40}}, {"facts": {"landed_tree": None}},
    {"facts": {"ci_run": 456}}, {"facts": {"ci": "failure"}},
    {"proof": {"ci": 1}, "facts": {"ci_run": True}},
    {"proof": {"ci": True}, "facts": {"ci_run": 1}},
    *({"facts": {"ci_attempt": value}} for value in (None, True, 1.0, "1", 0, 2)),
])
async def test_legacy_attempt_requires_exact_evidence(sqlite_db, changes):
    revision, stamp, _ = await _legacy(sqlite_db, **changes)
    with pytest.raises(TaskBusy):
        await _return(revision, stamp)
    async with sqlite_db() as s:
        assert not await s.scalar(select(Event.id).where(Event.kind == "metadata_updated"))
        assert "post_release_verification_goal" not in (await s.get(Item, ("office_pm", "t1"))).body
