"""Трекер задач, шаг 1: события пишутся в той же транзакции, heartbeat не двигает прогресс."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from vera_shared.db.models_room import EVENT_KINDS, RoomTaskEventRow, RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.task_events import list_events, record_event

pytestmark = pytest.mark.asyncio


async def kinds(get_session, task_id: str = "T") -> list[str]:
    async with get_session() as s:
        return [e["kind"] for e in await list_events(s, room="main", task_id=task_id)]


async def row(get_session, task_id: str = "T") -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, ("main", task_id))


async def test_open_and_claim_write_created_then_claimed(sqlite_db):
    await tasks.open_task(room="main", task_id="T", agent="claude", title="t", paths=None)
    await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    assert await kinds(sqlite_db) == ["created", "claimed"]


async def test_claim_of_new_task_writes_created_and_claimed(sqlite_db):
    await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    assert await kinds(sqlite_db) == ["created", "claimed"]


async def test_reclaim_by_holder_only_moves_the_mark(sqlite_db):
    await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=120)
    assert await kinds(sqlite_db) == ["created", "claimed"]
    assert (await row(sqlite_db)).holder_seen_at is not None


async def test_extend_only_writes_no_event_and_leaves_progress_untouched(sqlite_db):
    t = await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.update(room="main", task_id="T", agent="claude",
                       fencing_token=t["fencing_token"], extend_seconds=300)
    assert await kinds(sqlite_db) == ["created", "claimed"]
    r = await row(sqlite_db)
    assert r.holder_seen_at == r.updated_at and r.lease_until.isoformat() > t["lease_until"]
    assert r.last_progress_at is None and r.last_progress_text is None


async def test_note_or_status_is_progress_and_sets_last_progress(sqlite_db):
    t = await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.update(room="main", task_id="T", agent="claude",
                       fencing_token=t["fencing_token"], note="half done")
    r = await row(sqlite_db)
    assert (await kinds(sqlite_db))[-1] == "progress"
    assert r.last_progress_text == "half done" and r.last_progress_at is not None
    stamp = r.last_progress_at
    await tasks.update(room="main", task_id="T", agent="claude",
                       fencing_token=t["fencing_token"], extend_seconds=300)
    assert (await row(sqlite_db)).last_progress_at == stamp


async def test_status_without_note_is_progress(sqlite_db):
    t = await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.update(room="main", task_id="T", agent="claude",
                       fencing_token=t["fencing_token"], status="blocked")
    assert (await kinds(sqlite_db))[-1] == "progress"
    assert (await row(sqlite_db)).last_progress_text == "status: blocked"


@pytest.mark.parametrize(("status", "kind"), [("done", "done"), ("open", "released"),
                                              ("blocked", "released")])
async def test_release_kind_follows_status(sqlite_db, status, kind):
    t = await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.release(room="main", task_id="T", agent="claude",
                        fencing_token=t["fencing_token"], status=status)
    assert (await kinds(sqlite_db))[-1] == kind


async def test_claim_stores_session_and_account_and_legacy_call_still_works(sqlite_db):
    await tasks.claim(room="main", task_id="A", agent="claude", lease_seconds=60,
                      session="laptop", account="acc1")
    r = await row(sqlite_db, "A")
    assert (r.holder_session, r.holder_account) == ("laptop", "acc1")
    await tasks.claim(room="main", task_id="B", agent="claude", lease_seconds=60)
    r = await row(sqlite_db, "B")
    assert (r.holder_session, r.holder_account) == (None, None)


async def test_failed_update_leaves_no_event(sqlite_db):
    await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    with pytest.raises(tasks.StaleLease):
        await tasks.update(room="main", task_id="T", agent="claude", fencing_token=99,
                           note="x")
    assert await kinds(sqlite_db) == ["created", "claimed"]


async def test_unknown_kind_rejected_and_all_kinds_accepted(sqlite_db):
    expected = {
        "created", "claimed", "progress", "heartbeat", "paused", "resumed", "review",
        "blocked", "unblocked", "question", "answered", "ack_answer", "handoff_offer",
        "handoff_accept", "released", "done", "lease_expired", "watchdog_action",
        "waiting", "delegated_attestation", "metadata_updated", "cancelled", "recovered",
        "start_approved", "wait_resolved", "rebind", "run_unverified", "question_closed",
        "offer_sent", "offer_declined", "offer_expired", "offer_withdrawn", "offer_accepted",
        "ci_failed", "qa_required", "qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed",
    }
    assert sorted(EVENT_KINDS) == sorted(expected)
    async with sqlite_db() as s:
        with pytest.raises(ValueError, match="unknown"):
            await record_event(s, room="main", task_id="T", kind="bogus")
        for kind in sorted(expected):
            await record_event(s, room="main", task_id="T", kind=kind)
    assert await kinds(sqlite_db) == sorted(expected)


async def last_event(sqlite_db) -> RoomTaskEventRow:
    async with sqlite_db() as s:
        return (await s.scalars(
            select(RoomTaskEventRow).order_by(RoomTaskEventRow.id.desc()).limit(1))).one()


async def test_first_renewal_after_a_wait_is_recorded_once(sqlite_db):
    held = {"room": "main", "task_id": "T", "agent": "claude"}
    t = await tasks.claim(**held, lease_seconds=600)
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "T"))
        now = task.holder_seen_at
        task.holder_seen_at = now - timedelta(minutes=5)
        task.waiting_until = now - timedelta(minutes=1)
        await s.commit()
    for _ in range(2):
        await tasks.update(**held, fencing_token=t["fencing_token"], extend_seconds=600)
        await tasks.claim(**held, lease_seconds=600)
    assert await kinds(sqlite_db) == ["created", "claimed", "heartbeat"]
    assert (await last_event(sqlite_db)).data == {"wait_over": True}


async def test_renewal_with_another_session_is_recorded_once(sqlite_db):
    held = {"room": "main", "task_id": "T", "agent": "claude", "lease_seconds": 600}
    await tasks.claim(**held, session="one")
    for session in ("two", "two", None):
        await tasks.claim(**held, session=session)
    assert await kinds(sqlite_db) == ["created", "claimed", "heartbeat"]
    event = await last_event(sqlite_db)
    assert event.session == "two" and event.data == {"holder_changed": True}


async def test_metadata_edit_has_its_own_kind(sqlite_db):
    t = await tasks.claim(room="main", task_id="T", agent="claude", lease_seconds=60)
    await tasks.update(room="main", task_id="T", agent="claude", auto_pickup=True,
                       next_action="check", fencing_token=t["fencing_token"])
    assert await kinds(sqlite_db) == ["created", "claimed", "metadata_updated"]
    assert (await last_event(sqlite_db)).data == {
        "metadata_changed": True, "auto_pickup": True, "before": {"next_action": ""}}
