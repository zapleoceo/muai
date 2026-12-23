"""room_task_next and the server pickup in the order of batches. The race itself is in the PostgreSQL test."""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import update
from test_office_broker_executor import _ready, env  # noqa: F401
from test_office_self_pickup import _card, _join, _next
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import batch_queue, fitness
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.waiting_cards import waiting_cards
from vera_shared.room import task_queue, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/1"}]
OTHER_PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/2"}]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")


@pytest.fixture(autouse=True)
def coder(monkeypatch):
    """Files and pull requests need a passport of a coder. That check is not the subject here."""
    async def _fits(*_args):
        return fitness.Needs()

    monkeypatch.setattr(fitness, "withheld", _fits)


async def _add(db, *cards):
    async with db() as s:
        s.add_all(cards)


async def _finish(key, agent, instance):
    async with batch_queue.get_session() as s:
        fence = (await s.get(RoomTaskRow, ("main", key))).fencing_token
    await tasks.release(room="main", task_id=key, agent=agent, fencing_token=fence, status="done",
                        instance=instance)


def _two_batches():
    return [_card("a1", priority=1, refs=PR), _card("b1", priority=2, refs=OTHER_PR),
            _card("b2", priority=3, refs=OTHER_PR), _card("a2", priority=3, refs=PR)]


async def test_two_executors_lead_two_batches_to_the_end(sqlite_db, on) -> None:
    await _add(sqlite_db, *_two_batches())
    one, two = await _join("One"), await _join("Two")
    assert [await _next(instance=one), await _next(instance=two)] == ["a1", "b1"]
    await _finish("a1", "dot", one)
    assert await _next(instance=one) == "a2"
    await _finish("b1", "dot", two)
    assert await _next(instance=two) == "b2"


async def test_without_the_flag_the_queue_is_as_before(sqlite_db, monkeypatch) -> None:
    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)

    async def _never(*_args, **_kwargs):
        raise AssertionError("the rule must not run")

    monkeypatch.setattr(BatchQueue, "_plan", _never)
    await _add(sqlite_db, _card("a1", priority=1, refs=PR, paths=["a.py"]), _card("b1", refs=OTHER_PR),
               _card("a2", priority=3, refs=PR, paths=["a.py"]))
    one = await _join("One")
    assert [await _next(instance=one) for _ in range(4)] == ["a1", "b1", "a2", None]


async def test_shadow_only_logs_the_plan_and_once(sqlite_db, monkeypatch, caplog) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")
    await _add(sqlite_db, *_two_batches())
    one = await _join("One")
    with caplog.at_level(logging.INFO, logger=batch_queue.__name__):
        assert await _next(instance=one) == "a1"
        assert "next=a1 batches=a1+a2 | b1+b2" in caplog.text
        assert await _next(instance=one) == "b1"  # the plan names a2, the queue stays as it was
        assert "next=a2" in caplog.text


async def test_a_failed_shadow_plan_costs_nothing(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")

    async def _broken(*_args):
        raise RuntimeError("x")

    monkeypatch.setattr(BatchQueue, "_look", _broken)
    await _add(sqlite_db, _card("a1"))
    assert await _next(instance=await _join("One")) == "a1"


@pytest.mark.parametrize("fields", [
    {"status": "blocked"}, {"recovery_hold": True}, {"depends_on": ["gone"]}, {"auto_pickup": False},
    {"waiting_until": utc_naive_now() + timedelta(days=30)}, {"waiting_decision_owner": "owner"},
    {"pending_handoff_to": "codex"},
])
async def test_a_card_that_is_not_ready_is_in_no_batch(sqlite_db, on, monkeypatch, fields) -> None:
    await _add(sqlite_db, _card("held", priority=0, refs=PR, **fields), _card("free", priority=3, refs=PR),
               _card("first", priority=2))
    plans = []
    look = BatchQueue._look

    async def _spy(self, *args):
        found = await look(self, *args)
        plans.append(found[1])
        return found

    monkeypatch.setattr(BatchQueue, "_look", _spy)
    # "free" does not climb on the urgency of a card that nobody can take
    assert await _next(instance=await _join("One")) == "first"
    assert plans[0].batches == (("first",), ("free",))


async def test_files_in_work_wait_and_nobody_is_alarmed(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", priority=1, paths=["vera3/x"]), _card("a2", paths=["vera3/x/y.py"]))
    one, two = await _join("One"), await _join("Two")
    assert await _next(instance=one) == "a1"
    assert await _next(instance=two) is None
    async with sqlite_db() as s:
        assert (await waiting_cards(s, "main", utc_naive_now()))[0] == []
    await _finish("a1", "dot", one)
    assert await _next(instance=two) == "a2"


async def test_a_taken_batch_is_better_than_no_work(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", refs=PR), _card("a2", refs=PR))
    assert await _next(instance=await _join("One")) == "a1"
    assert await _next(instance=await _join("Two")) == "a2"


async def test_an_urgent_card_beats_the_batch_in_hand(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", refs=PR), _card("a2", refs=PR))
    one = await _join("One")
    assert await _next(instance=one) == "a1"
    await _add(sqlite_db, _card("p0", priority=0))
    assert await _next(instance=one) == "p0"


async def test_a_batch_taken_after_the_plan_goes_to_the_end(sqlite_db, on) -> None:
    """The second executor made its plan before the first claimed. The check at the claim corrects it."""
    await _add(sqlite_db, _card("a1", priority=1, refs=PR), _card("a2", priority=1, refs=PR), _card("b1"))
    queue = BatchQueue(room="main", agent="dot", instance_id="late")

    async def _yes(_s, _row):
        return True

    offered, first = [], await _join("One")
    async for key in queue.walk(["a1", "a2", "b1"], _yes):
        if not offered:
            assert await _next(instance=first) == "a1"
        async with sqlite_db() as s:
            offered.append((key, await queue.allows(s, await s.get(RoomTaskRow, ("main", key)))))
    assert offered[1:] == [("a2", False), ("b1", True), ("a2", True)]


async def test_a_relay_is_not_grouped(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", priority=1, paths=["a.py"]), _card("a2", paths=["a.py"]))
    assert await _next(instance=await _join("One")) == "a1"
    got = await task_queue.next_task(room="main", agent="vera", project=None, lease_seconds=60,
                                     session=None, account=None, relay=True)
    assert got["task_id"] == "a2"


@pytest.mark.parametrize(("flag", "taken"), [("on", "open"), ("off", "in_progress")])
async def test_a_server_executor_runs_no_two_cards_with_the_same_files(
        sqlite_db, pickup, monkeypatch, flag, taken) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", flag)
    ex = await _ready(sqlite_db, FakeBroker())
    for key in ("t1", "t2"):
        await open_task(sqlite_db, key)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(paths=["a.py"]))
        row = await s.get(RoomTaskRow, ("main", "t1"))
        row.status, row.lease_holder = "in_progress", "dot"
        row.lease_until = utc_naive_now() + timedelta(hours=1)
    await ex._pick()
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "t2"))).status == taken
