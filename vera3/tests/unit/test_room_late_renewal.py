"""A holder that comes late keeps the card while nobody took it (races are in integration/*_pg)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors import broker_runs
from vera_shared.office.pm_recovery import recover
from vera_shared.room import (
    handoff,
    owner_actions,
    task_cancel,
    task_progress,
    tasks,
    transitions,
    watchdog,
)
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"room": "main", "task_id": "late"}


async def hello(principal="claude", **kw):
    return (await register_instance(principal=principal, **kw))["instance"]


async def take(instance, agent="claude", **kw):
    return await tasks.claim(**KEY, agent=agent, lease_seconds=600, instance=instance, **kw)


async def write(instance, token=1, agent="claude"):
    return await tasks.update(**KEY, agent=agent, fencing_token=token, note="сделано", instance=instance)


async def expire(sqlite_db, **changes):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "late"))
        row.lease_until = utc_naive_now() - timedelta(minutes=5)
        for key, value in changes.items():
            setattr(row, key, value)


async def events(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == "late").order_by(RoomTaskEventRow.id)))


async def free(sqlite_db):
    """Two lease terms without progress: the watchdog returns the card to the queue."""
    assert (await watchdog.run_once(utc_naive_now() + timedelta(hours=3)))["actions"]


async def test_write_after_the_term_renews_the_same_lease(sqlite_db):
    mine, other = await hello(), await hello()
    await take(mine)
    await expire(sqlite_db)
    with pytest.raises(tasks.StaleLease, match="another instance"):
        await write(other)
    with pytest.raises(tasks.StaleLease):
        await write(mine, token=2)
    row = await write(mine)
    assert row["fencing_token"] == 1 and row["lease_until"] > utc_naive_now().isoformat()
    assert [e.kind for e in await events(sqlite_db)] == ["created", "claimed", "progress"]


async def test_claim_again_after_the_term_keeps_the_number_for_the_same_instance_only(sqlite_db):
    mine = await hello()
    await take(mine)
    await expire(sqlite_db)
    assert (await take(mine))["fencing_token"] == 1
    last = (await events(sqlite_db))[-1]
    assert (last.kind, last.data["mode"], last.fencing_token) == ("rebind", "renewed", 1)
    await expire(sqlite_db)
    assert (await take(await hello()))["fencing_token"] == 2
    with pytest.raises(tasks.StaleLease):
        await write(mine)


async def test_sessions_without_an_instance_are_not_taken_for_one(sqlite_db):
    await take(None)
    await expire(sqlite_db)
    assert (await take(None))["fencing_token"] == 2


async def test_card_freed_by_the_term_goes_back_to_its_holder(sqlite_db):
    mine = await hello()
    await take(mine)
    await free(sqlite_db)
    with pytest.raises(tasks.StaleLease):
        await write(await hello())
    row = await write(mine)
    assert (row["lease_holder"], row["status"], row["fencing_token"]) == ("claude", "in_progress", 1)
    await free(sqlite_db)
    assert (await take(mine))["fencing_token"] == 1


async def test_released_or_taken_card_is_not_regained(sqlite_db):
    mine = await hello()
    await take(mine)
    await free(sqlite_db)
    codex = await hello("codex")
    assert (await take(codex, "codex"))["fencing_token"] == 2
    with pytest.raises(tasks.StaleLease):
        await write(mine)
    await tasks.release(**KEY, agent="codex", fencing_token=2, status="open", instance=codex)
    with pytest.raises(tasks.StaleLease):
        await write(codex, 2, "codex")
    assert (await take(codex, "codex"))["fencing_token"] == 3


async def test_pause_of_the_owner_stops_the_return_of_a_freed_card(sqlite_db):
    mine = await hello()
    await take(mine)
    await free(sqlite_db)
    await owner_actions.pause_by_owner(**KEY, reason="подождать")
    with pytest.raises(tasks.StaleLease, match="paused by the owner"):
        await write(mine)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "late"))).lease_holder is None


async def test_late_holder_cancels_and_withdraws_the_offer(sqlite_db):
    mine = await hello()
    await take(mine)
    await handoff.offer(**KEY, agent="claude", fencing_token=1, to_agent="codex", instance=mine)
    await expire(sqlite_db)
    assert (await handoff.cancel(**KEY, agent="claude", fencing_token=1, instance=mine))["pending_handoff_to"] is None
    await expire(sqlite_db, created_by="dot")
    assert (await task_cancel.cancel(**KEY, agent="claude", fencing_token=1, reason="не нужно"))["status"] == "cancelled"


async def test_check_of_a_broker_run_does_not_prolong_its_lease(sqlite_db):
    from types import SimpleNamespace
    mine = await hello()
    await take(mine)
    who, run = SimpleNamespace(principal="claude", instance=mine), SimpleNamespace(**KEY, fencing=1)
    assert await broker_runs.lease_held(who, run)
    await expire(sqlite_db)
    assert not await broker_runs.lease_held(who, run)
    await task_progress.progress(**KEY, agent="claude", fencing_token=1, result="ok", instance=mine)
    assert await broker_runs.lease_held(who, run)


async def test_pause_of_the_owner_stops_a_late_write_to_a_held_card_and_keeps_its_text(sqlite_db):
    mine = await hello()
    await take(mine)
    await owner_actions.pause_by_owner(**KEY, reason="подождать")
    await write(mine)  # a live lease is not touched by the pause
    await expire(sqlite_db)
    for _ in range(2):
        with pytest.raises(tasks.StaleLease, match="paused by the owner.*сохранён в истории"):
            await tasks.update(**KEY, agent="claude", fencing_token=1, note="поздний итог", instance=mine)
    kept = [e for e in await events(sqlite_db) if e.text == "поздний итог"]
    assert [(e.kind, e.data) for e in kept] == [("metadata_updated", {"late_text": True})]  # a repeat adds nothing
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "late"))
    assert row.note == "сделано" and row.lease_until < utc_naive_now()


async def fields(sqlite_db):
    async with sqlite_db() as db:
        return transitions.left_by(await db.get(RoomTaskRow, ("main", "late")))


async def test_the_journal_names_the_holder_that_may_go_on(sqlite_db):
    mine, other = await hello(), await hello()
    await take(mine, session="s1", account="a1")
    before = await fields(sqlite_db)
    await expire(sqlite_db)
    await free(sqlite_db)
    assert set((await fields(sqlite_db)).values()) == {None}
    for stranger in (other, None):
        with pytest.raises(tasks.StaleLease):
            await write(stranger)
    assert (await write(mine))["status"] == "in_progress"
    assert await fields(sqlite_db) == before


async def test_a_card_freed_before_the_full_reset_goes_back_too(sqlite_db):
    """В прежних записях экземпляра нет, он остался в карточке."""
    mine = await hello()
    await take(mine)
    before = await fields(sqlite_db)
    await expire(sqlite_db)
    await free(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "late"))
        for name, value in before.items():
            setattr(row, name, value)
        gone = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "lease_expired"))
        gone.data = {key: value for key, value in gone.data.items() if key not in before}
    assert (await write(mine))["status"] == "in_progress"


async def test_a_card_returned_by_pm_after_the_term_goes_back_too(sqlite_db):
    mine = await hello()
    await take(mine)
    await expire(sqlite_db)
    assert not (await watchdog.run_once(utc_naive_now()))["actions"]
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "late"))
        assert row.lease_holder == "claude"
        now = utc_naive_now()
        label = (await attention_map(db, [row], now))["main", "late"]
        assert await recover(db, row, label, now, disconnected=True)
        assert row.status == "open" and row.lease_holder is None
    assert (await write(mine))["fencing_token"] == 1


async def _returned_after_an_old_record(sqlite_db, *, known):
    """Срок истёк при прежнем коде, а в очередь карточку вернул уже новый: в строке держателя нет."""
    mine, other = await hello(), await hello()
    await take(mine, session="s1")
    before = await fields(sqlite_db)
    await expire(sqlite_db)
    await free(sqlite_db)
    async with sqlite_db() as db:
        for event in await db.scalars(select(RoomTaskEventRow)):
            if event.kind == "lease_expired":
                event.data = {key: value for key, value in event.data.items() if key not in before}
            elif event.kind == "claimed" and not known:
                event.data = None
    return mine, other, before


async def test_an_old_record_takes_the_instance_from_the_claim(sqlite_db):
    mine, other, before = await _returned_after_an_old_record(sqlite_db, known=True)
    for stranger in (other, None):
        with pytest.raises(tasks.StaleLease):
            await write(stranger)
    assert (await write(mine))["fencing_token"] == 1
    assert await fields(sqlite_db) == before


async def test_an_unknown_instance_is_refused_with_the_reason(sqlite_db):
    mine, _, _ = await _returned_after_an_old_record(sqlite_db, known=False)
    for caller in (mine, None):
        with pytest.raises(tasks.StaleLease, match="не называет экземпляр"):
            await write(caller)
    assert (await take(mine))["fencing_token"] == 2
