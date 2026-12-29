"""A refused claim stays in the journal of its card: once, without the secret of the handle."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_office_batch_queue import _add
from test_office_batch_quota import _held
from test_office_self_pickup import _card, _join
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import claim_refusals, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _refused(handle, key="a1"):
    with pytest.raises(tasks.TaskBusy) as refused:
        await tasks.claim(room="main", task_id=key, agent="codex", lease_seconds=60, instance=handle)
    return str(refused.value)


async def _said(db):
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id)))


async def _busy(db):
    await _add(db, _held("a1", await _join("Holder"), fencing_token=1))
    return await _join("One", "codex")


async def test_a_refusal_is_an_event_of_the_card(sqlite_db) -> None:
    one = await _busy(sqlite_db)
    reason = await _refused(one)
    (event,) = await _said(sqlite_db)
    ident, secret = one.split("~")
    assert event.data == {"action": "claim_refused", "instance_id": ident, "reason": reason}
    assert (event.agent, event.source_kind) == ("codex", "service") and reason in event.text
    assert secret not in f"{event.text}{event.data}{event.session}"
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "a1"))
    assert (row.lease_holder, row.fencing_token) == ("dot", 1)


async def test_the_same_reason_is_said_once_an_hour_even_if_the_lease_was_renewed(sqlite_db) -> None:
    one = await _busy(sqlite_db)
    await _refused(one)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(lease_until=utc_naive_now() + timedelta(hours=3)))
    await _refused(one)
    assert len(await _said(sqlite_db)) == 1
    await _refused(await _join("Two", "codex"))
    assert len(await _said(sqlite_db)) == 2
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskEventRow).values(at=utc_naive_now() - timedelta(minutes=61)))
    await _refused(one)
    assert len(await _said(sqlite_db)) == 3


@pytest.mark.parametrize("key", ["closed", "missing"])
async def test_a_closed_or_a_missing_card_gets_no_event(sqlite_db, key) -> None:
    await _add(sqlite_db, _card("closed", status="done"))
    await claim_refusals.note_refusal(room="main", task_id=key, agent="codex", session=None, instance=None, reason="no")
    assert not await _said(sqlite_db)
