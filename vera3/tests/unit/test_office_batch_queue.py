"""room_task_next and the server pickup in the order of batches. The race itself is in the PostgreSQL test."""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import event, update
from test_office_broker_executor import _ready, env  # noqa: F401
from test_office_self_pickup import _card, _join, _next
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db import engine as engine_module
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_queue, batch_quota, fitness, quota_order
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.batch_quota import Left
from vera_shared.office.files_in_work import MAX_LOOKS, RUN_LIMIT
from vera_shared.office.waiting_cards import waiting_cards
from vera_shared.room import task_queue, tasks
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/1"}]
OTHER_PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/2"}]


@pytest.fixture
def on(monkeypatch):
    """The subscription has room for every batch. What it has is the subject of test_office_batch_quota."""
    async def _plenty(*_args):
        return Left(100, "reserve")

    monkeypatch.setattr(batch_quota, "cards_left", _plenty)
    monkeypatch.setattr(quota_order, "UNKNOWN", Left(100, "reserve"))  # of a caller without an instance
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
    return [_card("a1", priority=1, refs=PR, paths=["a1.py"]), _card("b1", priority=2, refs=OTHER_PR),
            _card("b2", priority=2, refs=OTHER_PR), _card("a2", priority=3, refs=PR, paths=["a2.py"]),
            _card("c", priority=2)]


async def test_two_executors_lead_two_batches_to_the_end(sqlite_db, on) -> None:
    await _add(sqlite_db, *_two_batches())
    one, two = await _join("One"), await _join("Two")
    assert [await _next(instance=one), await _next(instance=two)] == ["a1", "b1"]
    await _finish("a1", "dot", one)
    await _finish("b1", "dot", two)
    # nobody holds a batch now, only what each has finished leads it past the more urgent "c"
    assert [await _next(instance=one), await _next(instance=two)] == ["a2", "b2"]


async def test_without_the_flag_the_queue_is_as_before(sqlite_db, monkeypatch) -> None:
    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)

    async def _never(*_args, **_kwargs):
        raise AssertionError("the rule must not run")

    monkeypatch.setattr(BatchQueue, "work", _never)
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
        assert "next=a1 batch=a1+a2 withheld=-" in caplog.text
        assert await _next(instance=one) == "b1"  # the plan names a2, the queue stays as it was
        assert "next=a2 batch=a2 withheld=-" in caplog.text


async def test_a_failed_shadow_plan_costs_nothing(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")

    async def _broken(*_args):
        raise RuntimeError("x")

    monkeypatch.setattr(BatchQueue, "_look", _broken)
    await _add(sqlite_db, _card("a1"))
    assert await _next(instance=await _join("One")) == "a1"


async def test_the_log_never_names_private_or_jira_cards(sqlite_db, monkeypatch, caplog) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")
    jira = [{"kind": "url", "ref": "https://x.atlassian.net/browse/AB-12"}]
    await _add(sqlite_db, _card("secret", priority=0, personal=True, paths=["a.py"]),
               _card("sintos-1", priority=0, paths=["a.py"]), _card("work-1", priority=0, refs=jira),
               _card("plain", priority=3))
    with caplog.at_level(logging.INFO, logger=batch_queue.__name__):
        await _next(instance=await _join("One"))
    assert "next=plain batch=plain withheld=-" in caplog.text
    assert not any(name in caplog.text for name in ("secret", "sintos-1", "work-1"))


@pytest.mark.parametrize(("fields", "taken"), [
    ({}, None), ({"status": "blocked"}, "small"), ({"recovery_hold": True}, "small"),
    ({"depends_on": ["gone"]}, "small"), ({"auto_pickup": False}, "small"),
    ({"waiting_until": utc_naive_now() + timedelta(days=30)}, "small"),
    ({"waiting_decision_owner": "owner"}, "small"), ({"pending_handoff_to": "codex"}, "small"),
])
async def test_only_a_ready_card_keeps_files_for_itself(sqlite_db, on, fields, taken) -> None:
    await _add(sqlite_db, _card("held", priority=0, paths=["src/a.py"]))
    assert await _next(instance=await _join("One")) == "held"
    await _add(sqlite_db, _card("large", priority=1, paths=["src"], **fields),
               _card("small", priority=3, paths=["src/b.py"]))
    assert await _next(instance=await _join("Two")) == taken


async def test_a_large_card_is_not_starved_by_small_ones(sqlite_db, on) -> None:
    await _add(sqlite_db, *(_card(f"s{n:02}", priority=3, paths=[f"vera3/f{n}.py"]) for n in range(20)))
    who = {name: await _join(name) for name in ("One", "Two")}
    held = {name: await _next(instance=who[name]) for name in who}
    await _add(sqlite_db, _card("large", priority=1, paths=["vera3"]))
    done = []
    for _ in range(100):
        for name, instance in who.items():
            if held[name]:
                await _finish(held[name], "dot", instance)
                done.append(held[name])
            held[name] = await _next(instance=instance)
        assert not ("large" in held.values() and all(held.values()))
        if not any(held.values()):
            break
    assert len(done) == len(set(done)) == 21
    assert done.index("large") == 2  # right after the two that were in work


async def test_files_in_work_wait_and_nobody_is_alarmed(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", priority=1, paths=["vera3/x"]), _card("a2", paths=["vera3/x/y.py"]))
    one, two = await _join("One"), await _join("Two")
    assert await _next(instance=one) == "a1"
    assert await _next(instance=two) is None
    async with sqlite_db() as s:
        assert (await waiting_cards(s, "main", utc_naive_now()))[0] == []
    await _finish("a1", "dot", one)
    async with sqlite_db() as s:  # an hour old, but free only since this moment
        now = utc_naive_now()
        assert (await waiting_cards(s, "main", now))[0] == []
        (late,), _ = await waiting_cards(s, "main", now + timedelta(minutes=16))
        assert late.task_id == "a2" and now - late.since < timedelta(minutes=1)
    assert await _next(instance=two) == "a2"


async def test_a_taken_batch_is_better_than_no_work(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", refs=PR, paths=["a.py"]), _card("a2", refs=PR))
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
    await _add(sqlite_db, _card("a1", priority=1, refs=PR, paths=["a.py"]),
               _card("a2", priority=1, refs=PR, paths=["b.py"]), _card("b1"))
    queue = BatchQueue(room="main", agent="dot", instance_id="late")

    async def _ids():
        for key in ("a1", "a2", "b1"):
            yield key

    async def _yes(_s, _row):
        return True

    offered, first = [], await _join("One")
    async for key in queue.walk(_ids(), _yes):
        if not offered:
            assert await _next(instance=first) == "a1"
        async with sqlite_db() as s:
            offered.append((key, await queue.allows(s, await s.get(RoomTaskRow, ("main", key)))))
    assert [offer for offer in offered if offer[0] != "a1"] == [("a2", False), ("b1", True), ("a2", True)]


async def _mark(db, key, age):
    async with db() as s:
        await record_event(s, room="main", task_id=key, kind="progress", agent="broker-claude", fencing_token=1,
                           data={"broker_run": {"state": "submitting", "key": "k", "principal": "broker-claude"}})
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.task_id == key).values(
            at=utc_naive_now() - age))


@pytest.mark.parametrize(("age", "got"), [(timedelta(minutes=5), None), (timedelta(days=4), "free")])
async def test_a_run_without_a_lease_keeps_files_only_while_it_may_go_on(sqlite_db, on, age, got) -> None:
    await _add(sqlite_db, _card("run", paths=["a.py"]), _card("free", paths=["a.py"],
                                                              created_at=utc_naive_now() - timedelta(days=5)))
    await _mark(sqlite_db, "run", age)
    async with sqlite_db() as s:
        now = utc_naive_now()
        alarmed = {card.task_id: now - card.since for card in (await waiting_cards(s, "main", now))[0]}
    assert ("free" in alarmed) == bool(got)
    if got:  # since the run was over by its limit, not since the card was opened five days ago
        assert timedelta(0) <= age - RUN_LIMIT - alarmed["free"] + timedelta(minutes=1) < timedelta(minutes=2)
    assert await _next(instance=await _join("One")) == got


async def _statements(monkeypatch, instance, mode):
    seen = []
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    engine = engine_module._engine.sync_engine

    def _count(*_args):
        seen.append(1)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        await _next(instance=instance)
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    return len(seen)


@pytest.mark.parametrize("fields", [{}, {"depends_on": ["gone"]}])
async def test_a_long_queue_costs_a_fixed_number_of_queries(sqlite_db, monkeypatch, on, fields) -> None:
    """All files are busy, or kept by a hundred cards of which none is ready: the two worst cases."""
    await _add(sqlite_db, _card("held", priority=0, paths=["src/a.py"]))
    assert await _next(instance=await _join("One")) == "held"
    await _add(sqlite_db, *(_card(f"c{n:03}", paths=["src"], **fields) for n in range(100)),
               _card("small", priority=3, paths=["src/b.py"]), _card("other", priority=3))
    off = await _statements(monkeypatch, await _join("Off"), "off") if not fields else 0
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id != "held").values(
            status="open", lease_holder=None, lease_until=None))
    shadow = await _statements(monkeypatch, await _join("Shadow"), "shadow") if not fields else 0
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id != "held").values(
            status="open", lease_holder=None, lease_until=None))
    switched = await _statements(monkeypatch, await _join("On"), "on")
    assert shadow <= off + 9 and switched <= 40 + 10 * MAX_LOOKS * bool(fields)


async def test_a_relay_is_not_grouped(sqlite_db, on) -> None:
    await _add(sqlite_db, _card("a1", priority=1, refs=PR, paths=["a.py"]), _card("a2", refs=PR), _card("c", priority=3))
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
