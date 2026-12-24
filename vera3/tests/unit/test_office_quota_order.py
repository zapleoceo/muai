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
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_quota, quota_order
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


@pytest.mark.parametrize("known", [True, False])
async def test_an_unknown_rest_stops_a_claim_by_number(sqlite_db, known) -> None:
    await _add(sqlite_db, _card("a1", responsible="One"))
    with pytest.raises(tasks.TaskBusy, match="no_quota: unknown.*room_executor_report"):
        await _claim(await _join("One") if known else None)
    await _nothing_is_taken(sqlite_db)
    assert await _last(sqlite_db, "claimed") is None


async def test_an_order_passes_an_unknown_rest(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1", responsible="One"))
    await _event(sqlite_db, kind="created", source_kind="agent", agent="claude-duet", data={"assigned_to": "One"})
    await _claim(await _join("One"))
    event = await _last(sqlite_db, "claimed")
    assert event.data["over_quota"] == {"why": "unknown", "by": "Duet"} and "Duet" in event.text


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


@pytest.mark.parametrize("why", ["reserve", "unknown"])
@pytest.mark.parametrize(("sender", "owner", "by"), [
    ("Two", False, None), ("DOT", False, "DOT"), ("Two", True, "владелец")])
async def test_a_handoff_asks_too_unless_it_is_an_order(sqlite_db, sender, owner, by, why) -> None:
    holder = await _join(sender)
    await _add(sqlite_db, _held("a1", holder, fencing_token=1))
    one = await _join("One", "codex")
    if why == "reserve":
        await _report(one, _windows(81), agent="codex")
    await handoff.offer(room="main", task_id="a1", agent="dot", fencing_token=1, to_agent="codex", instance=holder,
                        owner_check=(lambda _row: None) if owner else None)
    accept = handoff.accept(room="main", task_id="a1", agent="codex", instance=one)
    if by is None:
        with pytest.raises(handoff.HandoffError, match=f"no_quota: {why}"):
            await accept
        async with sqlite_db() as s:
            row = await s.get(RoomTaskRow, ("main", "a1"))
        assert (row.lease_holder, row.fencing_token, row.pending_handoff_to) == ("dot", 1, "codex")
        return
    await accept
    taken = await _last(sqlite_db, "handoff_accept")
    assert taken.data["over_quota"] == {"why": why, "by": by} and by in taken.text


@pytest.mark.parametrize("mode", ["", "shadow"])
async def test_nothing_changes_unless_the_batches_are_on(sqlite_db, monkeypatch, mode) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(batch_quota, "cards_left", None)
    await _add(sqlite_db, _card("a1"))
    await _claim(await _low())
    assert "over_quota" not in (await _last(sqlite_db, "claimed")).data


@pytest.mark.parametrize("mode", ["", "shadow", "on"])
async def test_who_hands_a_card_over_is_asked_only_with_the_batches_on(sqlite_db, monkeypatch, mode) -> None:
    asked, handed_by = [], quota_order.handed_by

    async def _asked(*args):
        asked.append(1)
        return await handed_by(*args)

    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(quota_order, "handed_by", _asked)
    holder, one = await _join("DOT"), await _join("One", "codex")
    await _add(sqlite_db, _held("a1", holder, fencing_token=1))
    await handoff.offer(room="main", task_id="a1", agent="dot", fencing_token=1, to_agent="codex", instance=holder)
    await handoff.accept(room="main", task_id="a1", agent="codex", instance=one)
    assert len(asked) == (mode == "on")


async def _claim_anew(handle):
    return await tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=60, instance=handle, takeover=True)


@pytest.mark.parametrize("why", ["reserve", "unknown"])
async def test_a_takeover_from_another_session_needs_a_proved_rest(sqlite_db, why) -> None:
    """The principal is one for all sessions, the subscription is not."""
    other = await _report(await _join("Other"), _windows(0), provider="openai")
    one = await (_low() if why == "reserve" else _join("One"))
    await _add(sqlite_db, _held("a1", other, fencing_token=1))
    with pytest.raises(tasks.TaskBusy, match=f"no_quota: {why}"):
        await _claim_anew(one)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "a1"))
    assert (row.holder_instance, row.fencing_token) == (other.split("~")[0], 1)
    await _report(one, _windows(10))
    assert (await _claim_anew(one))["fencing_token"] == 2


async def test_a_takeover_by_order_passes(sqlite_db) -> None:
    await _add(sqlite_db, _held("a1", await _join("Other"), fencing_token=1, responsible="One"))
    await _event(sqlite_db, kind="created", source_kind="agent", agent="claude-duet", data={"assigned_to": "One"})
    await _claim_anew(await _low())
    assert (await _last(sqlite_db, "rebind")).data["over_quota"] == {"why": "reserve", "by": "Duet"}


@pytest.mark.parametrize(("known", "epoch", "fence"), [(True, 1, 1), (True, 0, 2), (False, None, 1)],
                         ids=["renewal", "rebind", "renewal without an instance"])
async def test_the_holder_itself_needs_no_proof_with_takeover_either(sqlite_db, known, epoch, fence) -> None:
    one = await _low() if known else None
    await _add(sqlite_db, _held("a1", one, fencing_token=1, holder_epoch=epoch))
    assert (await _claim_anew(one))["fencing_token"] == fence
