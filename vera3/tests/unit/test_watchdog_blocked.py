"""A blocked card asks its holder once. Without a holder it goes back to the queue, with the remarks of QA if any."""
from datetime import timedelta

import pytest
from dashboard import watchdog_blocked as wd
from legacy_cards import legacy_jira_cards
from sqlalchemy import func, select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office import pm_recovery
from vera_shared.room import task_progress, tasks
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _happened(key, at):
    """The database stamps events with its own clock. The last one gets the time of the test, however slow the run is."""
    async with get_session() as db:
        last = select(func.max(RoomTaskEventRow.id)).where(RoomTaskEventRow.task_id == key).scalar_subquery()
        await db.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.id == last).values(at=at))


async def _state(key, state, at=None):
    await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=1,
                                  state=state, reason="test")
    if at:
        await _happened(key, at)


async def _block(key, at=None):
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=3600)
    await _state(key, "blocked", at)


async def test_one_signal_per_block(sqlite_db):
    now = utc_naive_now()
    await _block("b", now)
    late = now + timedelta(seconds=61)
    assert not await wd.dispatch_blocked(now + timedelta(seconds=55))
    assert await wd.dispatch_blocked(late) == ["b"]
    assert not await wd._send("main", "b", late)  # second worker after acquiring the same lock
    await _state("b", "blocked")
    assert not await wd.dispatch_blocked(late)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "b"))
        assert row.responsible == "PM"
        assert row.next_checkpoint_at == late + timedelta(minutes=15)
        assert row.status == "blocked" and row.fencing_token == 1 and row.lease_holder == "claude"
        msg = (await db.scalars(select(RoomMessageRow))).one()
        assert (msg.to_agent, msg.status, msg.task_id) == ("claude", "request", "b")
        assert msg.body.startswith("claude,")
    await _state("b", "unblocked", late)
    await _state("b", "blocked", late)
    assert not await wd.dispatch_blocked(late + timedelta(seconds=59))
    assert await wd.dispatch_blocked(late + timedelta(seconds=61)) == ["b"]


async def test_pauses_waits_work_and_backlog(sqlite_db):
    now = utc_naive_now()
    with legacy_jira_cards():
        for key in ("p", "w", "d", "a", "b", "SINOS-1", "jira", "recover"):
            await _block(key)
    await _state("p", "paused")
    async with get_session() as db:
        for row in await db.scalars(select(RoomTaskRow)):
            row.responsible = "Acer_Vera"
            row.next_checkpoint_at = now + timedelta(hours=2)
            if row.task_id == "w":
                row.waiting_until = now + timedelta(hours=1)
            if row.task_id == "d":
                row.waiting_decision_owner = "owner"
            if row.task_id == "jira":
                row.project = "IT STEP"
            if row.task_id == "recover":
                row.recovery_hold = True
    late = now + timedelta(minutes=8)
    assert len(await wd.dispatch_blocked(late)) == 1
    assert len(await wd.dispatch_blocked(late + timedelta(minutes=1))) == 1
    assert not await wd.dispatch_blocked(late + timedelta(minutes=2))
    async with get_session() as db:
        assert set(await db.scalars(select(RoomMessageRow.task_id))) == {"a", "b"}
        for row in await db.scalars(select(RoomTaskRow)):
            assert row.responsible == "Acer_Vera"
            assert row.next_checkpoint_at == now + timedelta(hours=2)


async def test_direct_release_and_rollback(sqlite_db, monkeypatch, caplog):
    await tasks.claim(room="main", task_id="r", agent="claude", lease_seconds=3600)
    await tasks.release(room="main", task_id="r", agent="claude", fencing_token=1, status="blocked")
    late = utc_naive_now() + timedelta(minutes=3)

    async def fail(*args, **kwargs):
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch:
        patch.setattr(pm_recovery, "record_event", fail)
        assert await wd.dispatch_blocked(late) == []
    assert "main/r" in caplog.text and "rollback" in caplog.text
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "r"))
        assert row.status == "blocked" and row.responsible is None and row.next_checkpoint_at is None
    assert await wd.dispatch_blocked(late) == ["r"]
    assert not await wd.dispatch_blocked(late + timedelta(minutes=30))
    async with get_session() as db:
        assert not list(await db.scalars(select(RoomMessageRow)))  # nobody holds it, so nobody is asked
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "watchdog_action"))
        assert event.data["action"] == "pm_requeue" and "Нужно решение" not in event.text
        assert (await db.get(RoomTaskRow, ("main", "r"))).status == "open"  # nobody is waited for


async def _refused(key, now, *, verdict="qa_rejected", review="fix it", **fields):
    """Handed in, blocked, judged by QA. Then the lease ran out."""
    await _block(key, now)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        row.auto_pickup, row.project = True, "muai"
        for name, value in fields.items():
            setattr(row, name, value)
        await record_event(db, room="main", task_id=key, kind=verdict, agent="office-qa", fencing_token=1,
                           source_kind="service", data={"sha": "a" * 40, "review": review})


async def test_remarks_return_after_the_signal_once_the_holder_is_gone(sqlite_db):
    now = utc_naive_now()
    await _refused("q", now)
    assert await wd.dispatch_blocked(now + timedelta(minutes=2)) == ["q"]  # the holder is asked, the lease stays
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "q"))).lease_holder == "claude"
    late = now + timedelta(hours=2)
    assert await wd.dispatch_blocked(late) == ["q"]
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "q"))
        assert (row.status, row.lease_holder, row.fencing_token) == ("open", None, 1)
        assert len(list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.from_agent == "watchdog")))) == 1
    await tasks.claim(room="main", task_id="q", agent="claude", lease_seconds=60)
    async with get_session() as db:  # taken up and blocked again: these remarks were already returned
        row = await db.get(RoomTaskRow, ("main", "q"))
        row.status, row.lease_until = "blocked", late
    await wd.dispatch_blocked(late + timedelta(hours=1))
    async with get_session() as db:  # the abandoned block still goes back to the queue, without the old remarks
        assert (await db.get(RoomTaskRow, ("main", "q"))).status == "open"
        returns = [e.data for e in await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "watchdog_action")) if e.data.get("action") == "pm_requeue"]
        assert [r.get("block") for r in returns] == ["remarks", None]


@pytest.mark.parametrize("why", [
    {"recovery_hold": True}, {"waiting_decision_owner": "owner"}, {"pending_handoff_to": "dot"},
    {"depends_on": ["absent"]}])
async def test_the_watchdog_does_not_open_a_card_with_its_own_wait(sqlite_db, why):
    """The owner's wait and hold end by their own deadline (wait_expiry), a hand-over and a dependency by their event."""
    now = utc_naive_now()
    await _refused("q", now, **why)
    await wd.dispatch_blocked(now + timedelta(hours=2))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "q"))
        assert row.status == "blocked" and row.lease_holder == "claude"


async def test_a_new_episode_without_a_block_event_gets_its_own_signal(sqlite_db):
    """The status came back to blocked with no event and under the same fence: a second message, not a duplicate key."""
    now = utc_naive_now()
    await _block("b", now)
    late = now + timedelta(seconds=61)
    assert await wd.dispatch_blocked(late) == ["b"]
    for _ in range(3):
        await _state("b", "unblocked", now)
        async with get_session() as db:
            (await db.get(RoomTaskRow, ("main", "b"))).status = "blocked"
        assert await wd.dispatch_blocked(late) == ["b"]
        assert await wd.dispatch_blocked(late) == []
    async with get_session() as db:
        found = list(await db.scalars(select(RoomMessageRow.message_id)))
        assert len(found) == len(set(found)) == 4
        assert (await db.get(RoomTaskRow, ("main", "b"))).fencing_token == 1


@pytest.mark.parametrize("minutes", [1.5, 30])
async def test_one_failed_card_does_not_stop_the_pass(sqlite_db, monkeypatch, caplog, minutes):
    now = utc_naive_now()
    for key in ("a", "b", "c"):
        await _block(key, now)
    send = wd.add_message

    async def fail(db, **message):
        if message["task_id"] == "a":
            raise RuntimeError("no luck")
        return await send(db, **message)

    late = now + timedelta(minutes=minutes)
    with monkeypatch.context() as patch:
        patch.setattr(wd, "add_message", fail)
        assert await wd.dispatch_blocked(late) + await wd.dispatch_blocked(late) == ["b", "c"]
    assert "main/a" in caplog.text and "no luck" in caplog.text
    assert await wd.dispatch_blocked(late) == ["a"]
