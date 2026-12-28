"""A card given back before its wait is over is not handed out earlier, and everything that ends a wait still does."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.console.queue_view import board_view
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from test_office_batch_queue import _add
from test_office_self_pickup import _card, _join
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.offers_repo import can_receive_offer, offer_candidates
from vera_shared.room import task_wait, tasks
from vera_shared.room.owner_task_actions import continue_by_owner
from vera_shared.room.task_card import read_card
from vera_shared.room.task_queue import next_task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True, params=["off", "shadow", "on"])
def mode(monkeypatch, request):
    monkeypatch.setenv("OFFICE_PM_BATCHES", request.param)
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    if request.param == "on":  # the quota and the passport are not the subject here
        monkeypatch.setattr("vera_shared.office.batch_quota.cards_left", _plenty)


async def _plenty(*_args, **_kw):
    from vera_shared.office.batch_quota import Left

    return Left(9, "reserve")


async def _returned(db, status="open", *, expired=False, decision_owner=None):
    """Taken, set to wait for ten minutes and given back."""
    one, two = await _join("One"), await _join("Two")
    await _add(db, _card("a1"))
    card = await tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=600, instance=one)
    held = {"room": "main", "task_id": "a1", "agent": "dot", "fencing_token": card["fencing_token"], "instance": one}
    await task_wait.wait(**held, until_seconds=600, reason="the build runs", decision_owner=decision_owner)
    if expired:
        await _expire(db)
    return two, await tasks.release(**held, status=status)


async def _expire(db):
    async with db() as s:
        (await s.get(RoomTaskRow, ("main", "a1"))).waiting_until = utc_naive_now() - timedelta(seconds=1)


async def _next(instance):
    got = await next_task(room="main", agent="dot", project=None, session=None, account=None, lease_seconds=60,
                          instance=instance)
    return got and got["task_id"]


async def test_nobody_gets_it_before_the_time(sqlite_db) -> None:
    two, card = await _returned(sqlite_db)
    assert (card["status"], card["lease_holder"], card["waiting_reason"]) == ("open", None, "the build runs")
    assert card["waiting_until"] and await _next(two) is None
    now = utc_naive_now()
    async with sqlite_db() as s:
        assert not await can_receive_offer(s, await s.get(RoomTaskRow, ("main", "a1")), now, "vera")
        assert not await offer_candidates(s, "main", since=now - timedelta(hours=1), now=now,
                                          projects=frozenset({"muai"}), limit=9)
    assert await free_ready_cards(now) == []


async def test_it_comes_back_by_its_time(sqlite_db) -> None:
    two, _ = await _returned(sqlite_db)
    await _expire(sqlite_db)
    overdue = (await read_card(room="main", task_id="a1", events=10))["task"]["attention"]
    assert overdue["board_stage"] == "stuck" and "срок ожидания вышел" in overdue["label"]
    assert overdue["board_action"]["condition"] == "the build runs"
    assert await free_ready_cards(utc_naive_now()) == ["a1"]
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "a1"))).waiting_until is None
        assert (await s.scalar(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.kind == "watchdog_action")))["action"] == "pm_requeue"
    assert await _next(two) == "a1"


async def test_an_order_to_take_it_by_its_number_works_at_once(sqlite_db) -> None:
    two, _ = await _returned(sqlite_db)
    card = await tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=60, instance=two)
    assert (card["status"], card["waiting_until"], card["waiting_reason"]) == ("in_progress", None, None)


@pytest.mark.parametrize(("status", "expired"), [("done", False), ("blocked", False), ("open", True)])
async def test_the_wait_ends_with_the_other_returns(sqlite_db, status, expired) -> None:
    _, card = await _returned(sqlite_db, status, expired=expired)
    assert (card["status"], card["waiting_until"], card["waiting_reason"]) == (status, None, None)


async def test_the_owner_continues_it_at_once(sqlite_db) -> None:
    two, _ = await _returned(sqlite_db)
    act = {"room": "main", "task_id": "a1", "reason": "take it"}
    card = await continue_by_owner(**act)
    assert (card["changed"], card["status"], card["waiting_until"], card["waiting_reason"]) == (True, "open", None, None)
    assert not (await continue_by_owner(**act))["changed"]
    assert await _next(two) == "a1"


async def test_the_owner_does_not_end_the_wait_of_a_live_lease(sqlite_db) -> None:
    one = await _join("One")
    await _add(sqlite_db, _card("a1"))
    card = await tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=600, instance=one)
    await task_wait.wait(room="main", task_id="a1", agent="dot", fencing_token=card["fencing_token"], instance=one,
                         until_seconds=600, reason="the build runs")
    with pytest.raises(tasks.TaskBusy):
        await continue_by_owner(room="main", task_id="a1", reason="take it")
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "a1"))).waiting_until



async def test_released_wait_keeps_real_board_state_reason_and_deadline(sqlite_db):
    two, released = await _returned(sqlite_db, decision_owner="DOT")
    now = utc_naive_now()
    detail = (await read_card(room="main", task_id="a1", events=10))["task"]
    assert detail["lease_holder"] is None and detail["waiting_until"] == released["waiting_until"]
    attention = detail["attention"]
    assert attention["state"] == attention["board_stage"] == "waiting"
    assert "ждёт до" in attention["label"] and "никто не взял" not in attention["label"]
    assert attention["board_action"] == {"role": "Ожидание", "actor": "DOT",
                                         "availability": "configured", "condition": "the build runs"}
    [item] = (await board_view(now)).items
    assert item.holder is None and item.state == item.board_stage == "waiting"
    assert item.attention_reason == "the build runs" and item.waiting_until is not None
    assert not item.wait_elapsed and await _next(two) is None
    assert await free_ready_cards(now) == []
    await _expire(sqlite_db)
    overdue = (await read_card(room="main", task_id="a1", events=10))["task"]["attention"]
    assert overdue["board_stage"] == "waiting" and "срок проверки вышел" in overdue["label"]
    assert overdue["board_action"]["actor"] == "DOT" and overdue["board_action"]["condition"] == "the build runs"
    assert await free_ready_cards(utc_naive_now()) == ["a1"]
    assert await _next(two) == "a1"
