"""A card created while every broker executor is busy gets an offer once one of them is free."""
from __future__ import annotations

import asyncio
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import open_task, router  # noqa: E402
from test_office_broker_executor import (  # noqa: E402, F401
    FakeBroker,
    _ready,
    env,
)
from test_office_broker_retry import _age, _claim, _events, _offers  # noqa: E402
from vera_shared.db.models_room import RoomTaskRow  # noqa: E402
from vera_shared.office.dispatch import live, retry, shadow  # noqa: E402
from vera_shared.office.ports.router import RouteContext, RouteOutcome  # noqa: E402
from vera_shared.room.owner_actions import (  # noqa: E402
    pause_by_owner,
    resume_by_owner,
)
from vera_shared.timeutil import utc_naive_now  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def offer_missed(monkeypatch):
    monkeypatch.setenv("OFFICE_OFFER_MISSED", "on")


AFTER_ROUNDS = timedelta(seconds=25)  # the first offer window lasts 20 seconds


async def _hold(db, ex, *, until: timedelta) -> None:
    """The only slot is taken by another card, so the router finds nobody free."""
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "other"))
        if row is None:
            row = RoomTaskRow(room="main", task_id="other", created_by="dima", status="in_progress",
                              fencing_token=1, paths=[], project="Office")
            s.add(row)
        row.lease_holder, row.holder_instance = ex.holder.principal, ex.holder.instance_id
        row.lease_until = utc_naive_now() + until
        await s.commit()


async def _missed(db, broker: FakeBroker):
    """The card went through its whole first window while the executor was busy."""
    ex = await _ready(db, broker)
    await _hold(db, ex, until=timedelta(minutes=5))
    await open_task(db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 0
    await _age(db, AFTER_ROUNDS)
    assert await live.offer_due(router(), "main", "t1") == 0
    assert await _offers(db) == [] and await _events(db, "offer_declined") == []
    return ex


async def test_card_missed_by_a_busy_executor_is_offered_when_it_is_free(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _missed(sqlite_db, broker)
    assert await retry.retry_pass(router()) == 0  # still busy
    await _hold(sqlite_db, ex, until=timedelta(minutes=-1))
    assert await retry.retry_pass(router()) == 1  # the very next pass, without the pause of a refusal
    (offer,) = await _offers(sqlite_db)
    assert (offer.state, offer.offer_epoch) == ("sent", 2)
    assert await retry.retry_pass(router()) == 0
    await ex.tick()
    assert len(broker.submitted) == 1


async def test_card_the_dispatcher_never_saw_is_offered_too(sqlite_db, env) -> None:  # noqa: F811
    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    await _age(sqlite_db, AFTER_ROUNDS)  # the process was restarting during the first window
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("value", [None, "", "off", "maybe"])
async def test_missed_cards_are_left_alone_until_switched_on(sqlite_db, env, monkeypatch, value) -> None:  # noqa: F811
    if value is None:
        monkeypatch.delenv("OFFICE_OFFER_MISSED")
    else:
        monkeypatch.setenv("OFFICE_OFFER_MISSED", value)
    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    await _age(sqlite_db, AFTER_ROUNDS)
    assert await retry.retry_pass(router()) == 0
    assert await retry.retry_due(router(), "main", "t1") == 0
    assert await _offers(sqlite_db) == []


async def test_card_paused_by_the_owner_gets_no_offer_until_resumed(sqlite_db, env) -> None:  # noqa: F811
    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    await _age(sqlite_db, AFTER_ROUNDS)
    await pause_by_owner(room="main", task_id="t1", reason="подождать")
    assert await retry.retry_pass(router()) == 0
    assert await _offers(sqlite_db) == []
    await resume_by_owner(room="main", task_id="t1", reason="можно")
    assert await retry.retry_pass(router()) == 1


async def test_first_rounds_keep_their_window(sqlite_db, env) -> None:  # noqa: F811
    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    assert await retry.retry_pass(router()) == 0


async def test_old_card_without_an_offer_is_not_given_up(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _missed(sqlite_db, broker)
    await _claim(ex, broker, frozenset())
    await _age(sqlite_db, retry.WAIT_LIMIT * 3)
    assert await retry.retry_pass(router()) == 0
    assert await _events(sqlite_db, "watchdog_action") == []
    await _hold(sqlite_db, ex, until=timedelta(minutes=-1))
    await _claim(ex, broker, frozenset({"office"}))
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("change", [
    {"auto_pickup": False}, {"status": "blocked"}, {"recovery_hold": True},
    {"waiting_until": timedelta(hours=1)}, {"project": "Personal"},
])
async def test_held_card_stays_without_an_offer(sqlite_db, env, change) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _missed(sqlite_db, broker)
    await _hold(sqlite_db, ex, until=timedelta(minutes=-1))
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        for key, value in change.items():
            setattr(row, key, utc_naive_now() + value if key == "waiting_until" else value)
        await s.commit()
    assert await retry.retry_pass(router()) == 0


async def test_self_pickup_project_is_left_to_its_executors(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office")
    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    await _age(sqlite_db, AFTER_ROUNDS)
    assert await retry.retry_pass(router()) == 0
    assert await retry.retry_due(router(), "main", "t1") == 0
    assert await _offers(sqlite_db) == []


class _ColdRouter:
    """The first call after a pause is slower than the limit, the next one is quick."""

    def __init__(self, cold: int) -> None:
        self.cold, self.calls = cold, 0

    async def decide(self, ctx, now):
        self.calls += 1
        if self.calls <= self.cold:
            await asyncio.sleep(30)
        return RouteOutcome("picked", None, ("li_a",))


@pytest.mark.parametrize("cold,reason,calls", [(0, "picked", 1), (1, "picked", 2), (5, "router_timeout", 2)])
async def test_slow_first_answer_of_the_router_is_asked_once_more(monkeypatch, cold, reason, calls) -> None:
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 0.02)
    slow = _ColdRouter(cold)
    outcome = await shadow.decide_bounded(slow, RouteContext("main", "t1", "Office", "default", 1), utc_naive_now())
    assert (outcome.reason, slow.calls) == (reason, calls)
