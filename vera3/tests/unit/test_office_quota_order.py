"""A card taken by its number or handed over: when the subscription refuses, and what the journal says otherwise."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from test_office_batch_queue import _add
from test_office_batch_quota import (  # noqa: F401
    _held,
    _nothing_is_taken,
    _report,
    _windows,
    switched_on,
)
from test_office_self_pickup import _card, _join
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_quota
from vera_shared.room import handoff, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _claim(handle, key="a1", agent="dot"):
    return await tasks.claim(room="main", task_id=key, agent=agent, lease_seconds=60, instance=handle)


async def _low(name="One"):
    return await _report(await _join(name), _windows(81))


async def _last(db, kind):
    async with db() as s:
        return await s.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == kind).order_by(RoomTaskEventRow.id.desc()).limit(1))


async def _event(db, kind, **fields):
    async with db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="a1", kind=kind, **fields))


async def test_a_known_reserve_stops_a_claim_by_number(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1"))
    with pytest.raises(tasks.TaskBusy, match="no_quota: reserve"):
        await _claim(await _low())
    await _nothing_is_taken(sqlite_db)


async def test_an_unknown_rest_is_marked_in_the_journal(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1"))
    assert (await _claim(await _join("One")))["lease_holder"] == "dot"
    event = await _last(sqlite_db, "claimed")
    assert event.data["over_quota"] == {"why": "unknown", "by": None} and "не подтверждён" in event.text


async def test_with_room_there_is_no_mark(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1"))
    await _claim(await _report(await _join("One"), _windows(10)))
    event = await _last(sqlite_db, "claimed")
    assert "over_quota" not in event.data and event.text is None


@pytest.mark.parametrize("minutes", [30, -5])
async def test_the_holder_goes_on_with_its_card(sqlite_db, minutes) -> None:
    one = await _low()
    await _add(sqlite_db, _held("a1", one, fencing_token=1, lease_until=utc_naive_now() + timedelta(minutes=minutes)))
    assert (await _claim(one))["lease_holder"] == "dot"


async def test_a_request_of_the_office_needs_proof(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1", responsible="One"), ConsoleStudioItemRow(
        kind="inbox_delivery", id="d1", body={"room": "main", "task": "a1", "state": "sent", "target": "One"}))
    with pytest.raises(tasks.TaskBusy, match="no_quota: unknown"):
        await _claim(await _join("One"))
    await _nothing_is_taken(sqlite_db)


@pytest.mark.parametrize(("event", "by"), [
    ({"kind": "metadata_updated", "source_kind": "human", "agent": "owner", "data": {"after": {"responsible": "One"}}},
     "владелец"),
    ({"kind": "created", "source_kind": "agent", "agent": "claude-duet", "data": {"assigned_to": "One"}}, "Duet"),
    ({"kind": "created", "source_kind": "agent", "agent": "codex", "data": {"assigned_to": "One"}}, None),
    ({"kind": "metadata_updated", "source_kind": "human", "agent": "owner", "data": {"after": {"responsible": "Two"}}},
     None)])
async def test_an_order_is_proved_by_the_journal(sqlite_db, event, by) -> None:
    await _add(sqlite_db, _card("a1", responsible="One"))
    await _event(sqlite_db, **event)
    one = await _low()
    if by is None:
        with pytest.raises(tasks.TaskBusy, match="no_quota: reserve"):
            await _claim(one)
        return
    await _claim(one)
    taken = await _last(sqlite_db, "claimed")
    assert taken.data["over_quota"] == {"why": "reserve", "by": by} and by in taken.text


async def test_an_order_for_another_session_does_not_help(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1", responsible="Two"))
    await _event(sqlite_db, kind="created", agent="claude-duet", data={"assigned_to": "Two"})
    with pytest.raises(tasks.TaskBusy, match="no_quota: reserve"):
        await _claim(await _low())


async def test_a_server_executor_has_no_choice_of_its_own(sqlite_db, monkeypatch) -> None:
    from vera_shared.office.quota_order import named_card

    await _add(sqlite_db, _card("a1"))
    async with sqlite_db() as s:
        verdict = await named_card(s, await s.get(RoomTaskRow, ("main", "a1")), "broker-claude", None)
    assert verdict.refusal.startswith("no_quota: unknown")


@pytest.mark.parametrize(("sender", "owner", "by"), [
    ("Two", False, None), ("DOT", False, "DOT"), ("Two", True, "владелец")])
async def test_a_handoff_asks_too_unless_it_is_an_order(sqlite_db, sender, owner, by) -> None:
    holder = await _join(sender)
    await _add(sqlite_db, _held("a1", holder, fencing_token=1))
    one = await _report(await _join("One", "codex"), _windows(81), agent="codex")
    await handoff.offer(room="main", task_id="a1", agent="dot", fencing_token=1, to_agent="codex", instance=holder,
                        owner_check=(lambda _row: None) if owner else None)
    accept = handoff.accept(room="main", task_id="a1", agent="codex", instance=one)
    if by is None:
        with pytest.raises(handoff.HandoffError, match="no_quota: reserve"):
            await accept
        async with sqlite_db() as s:
            assert (await s.get(RoomTaskRow, ("main", "a1"))).lease_holder == "dot"
        return
    await accept
    taken = await _last(sqlite_db, "handoff_accept")
    assert taken.data["over_quota"] == {"why": "reserve", "by": by} and by in taken.text


@pytest.mark.parametrize("mode", ["", "shadow"])
async def test_nothing_changes_unless_the_batches_are_on(sqlite_db, monkeypatch, mode) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(batch_quota, "cards_left", None)
    await _add(sqlite_db, _card("a1"))
    await _claim(await _low())
    assert "over_quota" not in (await _last(sqlite_db, "claimed")).data
