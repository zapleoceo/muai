"""An offer goes to a server executor only if its subscription carries the card, and its acceptance checks that again.
A session gets it at any rest."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from office_e4_synthetic import accept_offer, open_task, router
from sqlalchemy import func, select
from test_office_accept import canary  # noqa: F401
from test_office_batch_queue import coder  # noqa: F401
from test_office_offer_batches import _offers, _sessions
from vera_mcp.tool_errors import refusal_text
from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_quota, pm_executor_selection
from vera_shared.office.batch_quota import UNKNOWN, Left, first_with_quota
from vera_shared.office.dispatch import live, retry
from vera_shared.office.ports.executor import NoQuota, OfferLost
from vera_shared.room.visit import visit_work
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SHARED = Path(batch_quota.__file__).resolve().parents[1]
NOTHING = [Left(0, "reserve"), Left(0, "shared"), UNKNOWN]


@pytest.fixture
def quota(monkeypatch):
    """Instance -> what its subscription carries. Whoever is not named here has plenty."""
    known = {}

    async def _look(_s, instance_id, _card, **_kw):
        return known.get(instance_id, Left(9, "reserve"))

    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")
    monkeypatch.setattr(batch_quota, "cards_left", _look)
    return known


@pytest.fixture
def servers(monkeypatch):
    """Every executor of the test counts as a server one."""
    async def _stops(_s, _instance_id):
        return True

    monkeypatch.setattr(batch_quota, "stops", _stops)


@pytest.mark.parametrize("left", [Left(0, "reserve"), UNKNOWN], ids=lambda left: left.why)
async def test_a_session_is_offered_and_accepts_a_card_at_any_rest(sqlite_db, canary, quota, left) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, None)
    quota[_id(one)] = left
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    assert (await accept_offer(one, (await _offers(sqlite_db))[0])).task_id == "t1"


def _id(handle):
    return handle.split("~")[0]


async def _untouched(db):
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        assert (row.status, row.lease_holder, row.fencing_token) == ("open", None, 0)
        assert not await s.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.kind.in_(("claimed", "offer_accepted"))))


@pytest.mark.parametrize("left", NOTHING, ids=lambda left: left.why)
async def test_a_server_without_quota_gets_no_offer_and_the_card_goes_to_another(
        sqlite_db, canary, quota, servers, left) -> None:  # noqa: F811
    one, two = await _sessions(sqlite_db, None, None)
    await open_task(sqlite_db, "t1")
    quota[_id(one)] = quota[_id(two)] = left
    for _ in range(3):
        assert await live.offer_due(router(), "main", "t1") == 0
    assert not await _offers(sqlite_db)
    await _untouched(sqlite_db)
    del quota[_id(two)]
    assert await live.offer_due(router(), "main", "t1") == 1
    assert [offer.executor_id for offer in await _offers(sqlite_db)] == [_id(two)]


@pytest.mark.parametrize("left", NOTHING, ids=lambda left: left.why)
async def test_an_acceptance_after_the_quota_is_gone_leaves_the_card_in_the_queue(
        sqlite_db, canary, quota, servers, left) -> None:  # noqa: F811
    one, two = await _sessions(sqlite_db, None, None)
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    (offer,) = await _offers(sqlite_db)
    who, other = (one, two) if offer.executor_id == _id(one) else (two, one)
    quota[_id(who)] = left
    with pytest.raises(NoQuota) as refused:
        await accept_offer(who, offer)
    assert isinstance(refused.value, OfferLost) and str(refused.value).startswith(f"{left.why}: ")
    assert left.why in refusal_text(refused.value) and "stays in the queue" in refusal_text(refused.value)
    await _untouched(sqlite_db)
    got = await visit_work(room="main", agent="claude", instance=other, project=None, session=None, account=None,
                           lease_seconds=60)
    assert got["task"]["task_id"] == "t1"
    with pytest.raises(OfferLost):  # and nobody gets it twice
        await accept_offer(who, offer)


async def test_a_stalled_card_is_offered_again_by_the_same_rule(sqlite_db, canary, quota, servers) -> None:  # noqa: F811
    one, two = map(_id, await _sessions(sqlite_db, None, None))
    await open_task(sqlite_db, "t1")
    quota[one] = Left(0, "reserve")

    async def _again(*ranked):
        async with sqlite_db() as s:
            return await live.reopen_offer(s, await s.get(RoomTaskRow, ("main", "t1")), utc_naive_now(),
                                           previous_epoch=None, ranked=ranked)

    assert not await _again(one)
    async with sqlite_db() as s:
        assert await s.get(OfficeTaskDispatchRow, ("main", "t1")) is None
    assert await _again(one, two)
    assert [offer.executor_id for offer in await _offers(sqlite_db)] == [two]


async def test_a_repeated_offer_goes_to_the_first_with_quota(sqlite_db, quota, servers, monkeypatch) -> None:
    quota["one"] = UNKNOWN

    async def _as_ranked(_s, *args):
        return args[-1]

    async def _split(_s, _project, ranked):
        return ranked, ()

    async def _none(*_args):
        return set()

    monkeypatch.setattr(pm_executor_selection, "eligible", _as_ranked)
    monkeypatch.setattr(retry.retry_repo, "split_busy", _split)
    monkeypatch.setattr(retry.retry_repo, "free_projects", _as_ranked)
    monkeypatch.setattr(retry.retry_repo, "with_open_offer", _none)
    monkeypatch.setattr(retry.offers_repo, "submitter_first", _as_ranked)
    row, plan = RoomTaskRow(room="main", task_id="t1", project="Office"), retry.RetryPlan(1, None, 0, 0, frozenset(), ())
    async with sqlite_db() as s:
        assert await retry._free_target(s, row, ("one", "two"), plan, utc_naive_now()) == "two"
        assert await retry._free_target(s, row, ("one",), plan, utc_naive_now()) is None


@pytest.mark.parametrize("mode", ["", "off", "shadow"])
async def test_without_the_mode_offers_do_not_look_at_the_quota(sqlite_db, canary, monkeypatch, mode) -> None:  # noqa: F811
    from vera_shared.office.executors import broker_reservations

    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(batch_quota, "cards_left", None)
    monkeypatch.setattr(broker_reservations, "_lock", None)
    one, = await _sessions(sqlite_db, None)
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    assert (await accept_offer(one, (await _offers(sqlite_db))[0])).task_id == "t1"
    async with sqlite_db() as s:
        assert await first_with_quota(s, ("main", "t1"), ["a", "b"]) == "a"
        assert await first_with_quota(s, ("main", "t1"), []) is None


async def test_the_lock_of_the_admission_always_comes_before_the_one_of_the_files() -> None:
    """Whoever counts the quota and leases a card takes both. The rest take only the second one."""
    found = {}
    for path in SHARED.rglob("*.py"):
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            calls = {getattr(node.func, "attr", getattr(node.func, "id", "")): node.lineno
                     for node in ast.walk(fn) if isinstance(node, ast.Call)}
            if "take_turn" in calls:
                found[f"{path.stem}.{fn.name}"] = calls["take_turn"] < calls["enter"]
    assert found == dict.fromkeys((
        "task_queue.next_task", "accept.office_accept", "broker_pickup._take", "task_take.claim", "handoff.accept"), True)
