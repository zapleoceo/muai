"""A session names its number once. After that the normal request, without the argument, gives a batch."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_office_batch_delivery import _ask, _ids, _listen, _set
from test_office_batch_queue import PR, _add, coder, on  # noqa: F401
from test_office_self_pickup import _card, _join
from test_office_silent_listener import SESSION, _register
from test_room_passport_poll import ctx
from test_short_tools import office  # noqa: F401
from vera_mcp.room_enrollment import briefing
from vera_mcp.room_inbox_wait import WORK_HINT, room_inbox_wait
from vera_mcp.tool_names import new_names
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_capacity, batch_quota
from vera_shared.office.batch_capacity import INVITATION, KEY
from vera_shared.office.batch_delivery import MAX_CARDS
from vera_shared.room import visit
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.room.task_queue import next_task

pytestmark = pytest.mark.asyncio


def _related(name="a", count=6):
    return [_card(f"{name}{n}", refs=PR, paths=[f"{name}{n}.py"]) for n in range(count)]


async def _capacity(db, instance):
    async with db() as s:
        return (await s.get(RoomLeaseInstanceRow, instance.split("~")[0])).client_info.get(KEY)


async def _held(db):
    async with db() as s:
        return list(await s.scalars(select(RoomTaskRow.task_id).where(RoomTaskRow.lease_holder.is_not(None))))


async def test_the_number_is_named_once(sqlite_db, on) -> None:  # noqa: F811
    one = await _join("One")
    assert (await _ask(one, batch=3))["action"] == "wait"
    await _add(sqlite_db, *_related())
    taken = await _ask(one, batch=None)
    assert taken["action"] == "claimed" and _ids(taken) == ["a0", "a1", "a2"]
    again = await _ask(one, batch=None)  # a lost answer: the whole batch is shown again, nothing is hidden
    assert again["action"] == "continue" and again["batch"] == taken["batch"]


async def test_a_client_that_never_named_it_gets_one_card(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_related())
    one = await _join("One")
    await _listen(sqlite_db, one)  # consent to common work is not a number
    for _ in range(2):
        assert "batch" not in await _ask(one, batch=None)
    assert await _held(sqlite_db) == ["a0"] and await _capacity(sqlite_db, one) is None


async def test_the_number_ends_with_the_registration(sqlite_db, on) -> None:  # noqa: F811
    """Another program may come back under the same instance, so it has to name its own number."""
    one = await _join("One")
    await _ask(one, batch=3)
    back = (await register_instance(principal="dot", label="One", resume=one, session="One"))["instance"]
    assert await _capacity(sqlite_db, back)  # the old mark is still there and must not count
    await _add(sqlite_db, *_related())
    assert "batch" not in await _ask(back, batch=None) and await _held(sqlite_db) == ["a0"]


async def test_the_number_of_one_session_is_not_for_another(sqlite_db, on) -> None:  # noqa: F811
    one, two = await _join("One"), await _join("Two")
    await _ask(one, batch=3)
    await _add(sqlite_db, *_related())
    assert "batch" not in await _ask(two, batch=None)


@pytest.mark.parametrize(("named", "asked", "given"), [(4, 2, 2), (2, 3, 3), (4, 1, 1), (100, None, MAX_CARDS)])
async def test_the_number_in_the_request_wins(sqlite_db, on, named, asked, given) -> None:  # noqa: F811
    one = await _join("One")
    await _ask(one, batch=named)
    await _add(sqlite_db, *_related())
    assert len(_ids(await _ask(one, batch=asked))) == given
    assert (await _capacity(sqlite_db, one))["cards"] == (asked or named)


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_nothing_changes_without_the_mode(sqlite_db, monkeypatch, mode) -> None:
    """Neither a number named now nor one left from the time when the mode was on."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")
    one, two = await _join("One"), await _join("Two")
    await _ask(one, batch=3)
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    empty = await _ask(two, batch=3)
    assert empty["reason"] == "Нет свободных задач для автоматической выдачи в выбранной очереди."
    assert await _capacity(sqlite_db, two) is None
    await _add(sqlite_db, *_related())
    taken = await _ask(one, batch=None)
    assert "batch" not in taken and taken["reason"] == "Задача принята. Проверьте условия и начните работу."
    assert await _held(sqlite_db) == ["a0"]


async def test_a_request_outside_a_visit_takes_one(sqlite_db, on) -> None:  # noqa: F811
    one = await _join("One")
    await _ask(one, batch=4)
    await _add(sqlite_db, *_related())
    task = await next_task(room="main", agent="dot", project=None, lease_seconds=60, session=None, account=None,
                           instance=one)
    assert "batch" not in task and await _held(sqlite_db) == ["a0"]


async def test_the_invitation_stops_when_the_number_is_known(sqlite_db, on) -> None:  # noqa: F811
    one = await _join("One")
    assert INVITATION in (await _ask(one, batch=None))["reason"]
    await _add(sqlite_db, *_related(count=1))
    assert INVITATION in (await _ask(one, batch=None))["reason"]
    assert INVITATION not in (await _ask(await _join("Two"), batch=2))["reason"]


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
async def test_every_way_to_work_invites_only_in_the_mode(sqlite_db, office, monkeypatch, mode) -> None:  # noqa: F811
    async def _plenty(*_args):
        return batch_quota.Left(9, "reserve")

    monkeypatch.setattr(batch_quota, "cards_left", _plenty)
    # Проба подсказки молча сдаётся через 1,5 с; первый прогон на занятом CI бывает дольше
    # (KeyError 'work_hint' в [off], PR #992). Как `_slow_machine` в test_room_idle_hint.py.
    real_timeout = asyncio.timeout
    monkeypatch.setattr(visit, "asyncio", SimpleNamespace(timeout=lambda _seconds: real_timeout(30)))
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    async with office() as o:
        entered = await o.call("claude", "hello", model="fixture-1", session="Laptop")
        first = await o.call("claude", "task_next", instance=entered["instance"])
    with writing_as(AGENT):
        handle = await _register(monkeypatch)
        await _add(sqlite_db, _card("a1"))
        hint = (await room_inbox_wait(ctx(), instance=handle, session=SESSION, timeout_s=1))["work_hint"]
    told = briefing({"epoch": 1})["pm_briefing"]["instruction"]
    if mode == "on":
        assert INVITATION in told and hint == f"{WORK_HINT} {INVITATION}"
        assert all(new_names(INVITATION) in text for text in (entered["next"], first["reason"]))
    else:
        assert entered["next"] == "inbox, затем task_next" and hint == WORK_HINT
        assert not any("batch" in text for text in (told, first["reason"]))


async def test_the_short_and_the_long_tool_need_no_argument(sqlite_db, office, on) -> None:  # noqa: F811
    async with office() as o:
        me = {"instance": await o.enter("claude", session="Laptop", computer="Acer")}
        await o.call("claude", "room_task_next", **me, additional=True, batch=4)
        assert await _capacity(sqlite_db, me["instance"]) is None  # that request never gives a batch
        await o.call("claude", "task_next", **me, batch=4)
        await _add(sqlite_db, *_related(count=3))
        one = await o.call("claude", "room_task_next", **me, additional=True)
        assert "batch" not in one and await _held(sqlite_db) == ["a0"]
        await o.call("claude", "room_task_release", **me, task_id="a0", fencing_token=1, status="open")
        taken = await o.call("claude", "task_next", **me)
        assert [card["task_id"] for card in taken["batch"]["cards"]] == ["a0", "a1", "a2"]
        assert "batch.cards" in taken["reason"]
        assert (await o.call("claude", "room_task_next", **me))["batch"]["cards"] == taken["batch"]["cards"]


async def test_every_card_passes_the_same_checks(sqlite_db, on) -> None:  # noqa: F811
    one = await _join("One")
    await _ask(one, batch=4)
    await _add(sqlite_db, *_related(count=4))
    await _set(sqlite_db, "a1", personal=True)
    await _set(sqlite_db, "a2", recovery_hold=True)
    assert _ids(await _ask(one, batch=None)) == ["a0", "a3"]


async def test_a_mark_sent_by_a_client_is_not_a_number(sqlite_db, on) -> None:  # noqa: F811
    forged = (await register_instance(principal="dot", label="F", session="F", client_info={
        "executor_model": "gpt-6", KEY: {"epoch": 1, "cards": 4}}))["instance"]
    async with sqlite_db() as s:
        row = await s.get(RoomLeaseInstanceRow, forged.split("~")[0])
        assert batch_capacity.settle(row, None) is None
