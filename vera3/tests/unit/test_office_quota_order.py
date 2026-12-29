"""A card taken by its number or handed over: a session always gets it, a server executor needs room, and what the
journal says."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from test_office_batch_queue import _add
from test_office_batch_quota import (  # noqa: F401
    _held,
    _report,
    _servers,
    _windows,
    switched_on,
)
from test_office_self_pickup import _card, _join
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_quota, quota_order
from vera_shared.room import handoff, tasks
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _claim(handle, key="a1", agent="dot"):
    return await tasks.claim(room="main", task_id=key, agent=agent, lease_seconds=60, instance=handle)


async def _low(name="One"):
    return await _report(await _join(name), _windows(86))


async def _last(db, kind):
    async with db() as s:
        return await s.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == kind).order_by(RoomTaskEventRow.id.desc()).limit(1))


async def _event(db, kind, **fields):
    async with db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="a1", kind=kind, **fields))


@pytest.mark.parametrize("used", [86, 100])
async def test_a_session_takes_a_card_at_any_known_rest(sqlite_db, used) -> None:
    await _add(sqlite_db, _card("a1"))
    await _claim(await _report(await _join("One"), _windows(used)))
    event = await _last(sqlite_db, "claimed")
    assert event.data["over_quota"] == {"why": "reserve", "by": None} and event.text is None


@pytest.mark.parametrize("known", [True, False])
async def test_a_session_takes_a_card_at_an_unknown_rest(sqlite_db, known) -> None:
    await _add(sqlite_db, _card("a1", responsible="One"))
    await _claim(await _join("One") if known else None)
    assert (await _last(sqlite_db, "claimed")).data["over_quota"] == {"why": "unknown", "by": None}


async def test_a_silent_server_account_does_not_stop_the_sessions_of_its_provider(sqlite_db) -> None:
    """29.12.2026: one Claude account of the Broker without a fresh answer refused every Claude session."""
    await _servers(sqlite_db, answered=61)
    await _add(sqlite_db, _card("a1"))
    one = await _report(await _join("One"), _windows(10))
    assert (await _claim(one))["lease_holder"] == "dot"


async def test_ten_sessions_of_one_subscription_hold_ten_leases(sqlite_db) -> None:
    keys = [f"p{n}" for n in range(10)]
    await _add(sqlite_db, *[_card(key, paths=[f"{key}.py"]) for key in keys])
    handles = [await _report(await _join(f"S{n}"), _windows(90)) for n in range(10)]
    for key, handle in zip(keys, handles, strict=True):
        await _claim(handle, key)
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(RoomTaskRow)))
    assert {row.holder_instance for row in rows} == {handle.split("~")[0] for handle in handles}
    assert len(rows) == 10 and all(row.lease_until > utc_naive_now() for row in rows)


@pytest.mark.parametrize(("used", "answered", "why"), [(95.0, 0, "reserve"), (40.0, 61, "unknown")])
async def test_a_server_executor_still_needs_a_proved_rest(sqlite_db, used, answered, why) -> None:
    server, _ = await _servers(sqlite_db, used=used, answered=answered)
    await _add(sqlite_db, _card("a1"))
    async with sqlite_db() as s:
        verdict = await quota_order.named_card(s, await s.get(RoomTaskRow, ("main", "a1")), "broker-claude",
                                               LeaseIdentity(server.split("~")[0], 1))
    assert verdict.refusal.startswith(f"no_quota: {why}") and verdict.note is None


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
    await _claim(one)
    taken = await _last(sqlite_db, "claimed")
    assert taken.data["over_quota"] == {"why": "reserve", "by": by}
    assert by in taken.text if by else taken.text is None


async def test_an_order_for_another_session_does_not_help(sqlite_db) -> None:
    await _add(sqlite_db, _card("a1", responsible="Two"))
    await _event(sqlite_db, kind="created", agent="claude-duet", data={"assigned_to": "Two"})
    await _claim(await _low())
    assert (await _last(sqlite_db, "claimed")).data["over_quota"]["by"] is None


@pytest.mark.parametrize("why", ["reserve", "unknown"])
@pytest.mark.parametrize(("sender", "owner", "by"), [
    ("Two", False, None), ("DOT", False, "DOT"), ("Two", True, "владелец")])
async def test_a_handoff_passes_and_names_whose_order_it_was(sqlite_db, sender, owner, by, why) -> None:
    holder = await _join(sender)
    await _add(sqlite_db, _held("a1", holder, fencing_token=1))
    one = await _join("One", "codex")
    if why == "reserve":
        await _report(one, _windows(86), agent="codex")
    await handoff.offer(room="main", task_id="a1", agent="dot", fencing_token=1, to_agent="codex", instance=holder,
                        owner_check=(lambda _row: None) if owner else None)
    await handoff.accept(room="main", task_id="a1", agent="codex", instance=one)
    taken = await _last(sqlite_db, "handoff_accept")
    assert taken.data["over_quota"] == {"why": why, "by": by}
    assert by in taken.text if by else "сверх остатка" not in (taken.text or "")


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
async def test_a_takeover_from_another_session_passes_and_is_marked(sqlite_db, why) -> None:
    """The principal is one for all sessions, the subscription is not."""
    other = await _report(await _join("Other"), _windows(0), provider="openai")
    one = await (_low() if why == "reserve" else _join("One"))
    await _add(sqlite_db, _held("a1", other, fencing_token=1))
    assert (await _claim_anew(one))["fencing_token"] == 2
    assert (await _last(sqlite_db, "rebind")).data["over_quota"] == {"why": why, "by": None}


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
