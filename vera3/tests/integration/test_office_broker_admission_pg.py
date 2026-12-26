"""Допуск прогонов на живом Postgres: два процесса не займут одно последнее место."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from office_e4_synthetic import accept_offer, offered, ready_executor, set_policy
from test_office_broker_marks_pg import (  # noqa: F401
    BROKER,
    CASES,
    _card,
    pg_db,
    pytestmark,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_quota import Left
from vera_shared.office.executors.broker_port import (
    BrokerAccount,
    BrokerCapacity,
    BrokerQuotaWindow,
)
from vera_shared.office.executors.broker_reservations import read_load
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.broker_scale_host import HostSample
from vera_shared.office.executors.broker_scale_settings import ScaleSettings
from vera_shared.timeutil import utc_naive_now

SECOND = "broker-claude2"
MARK, OTHER = "a1" * 8, "b2" * 8


class _Member:
    static_parallel, active = 1, 0

    def __init__(self, principal: str = BROKER, name: str = "owner", mark: str = MARK) -> None:
        self.principal, self.login = principal, ("claude", name)
        now = self.capacity_at = datetime.now(UTC)
        at, reset = now.isoformat(), (now + timedelta(hours=2)).isoformat()
        self.last_account = BrokerAccount(name, "Max", tuple(
            BrokerQuotaWindow(window, 80.0, reset, at) for window in ("5h", "week")),
            fingerprint=mark)
        self.last_capacity = BrokerCapacity("agent:claude", True, 4, 0, 0, 4,
                                            frozenset({"office"}), self.last_account)


def _board(*members: _Member) -> ScaleBoard:
    """Отдельная доска — как отдельный процесс: общая у них только база."""
    now = datetime.now(UTC)
    board = ScaleBoard(ScaleSettings(mode="on", run_quota={"5h": 10.0, "week": 10.0}),
                       sampler=lambda: None)
    for minutes in (6, 3, 0):
        board.history.add(HostSample(now - timedelta(minutes=minutes), 16, 64000, 60000, 0, 0, 0.5))
    for member in members:
        board.join(member)
    return board


async def _process(db, task_id: str, me: _Member, *others: _Member) -> bool:
    async with _board(me, *others).admission(me) as room:
        await asyncio.sleep(0.05)
        if not room.fresh:
            return False
        async with db() as s:
            task = await s.get(RoomTaskRow, ("main", task_id))
            task.lease_holder = me.principal
            task.lease_until = utc_naive_now() + timedelta(minutes=15)
    return True


@pytest.mark.asyncio
async def test_two_processes_share_one_last_place(pg_db):  # noqa: F811
    for task_id in ("t1", "t2"):
        await _card(pg_db, task_id, ())
    assert sorted(await asyncio.gather(
        _process(pg_db, "t1", _Member()), _process(pg_db, "t2", _Member()))) == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mark", "taken"), [(MARK, [False, True]), (OTHER, [True, True])])
async def test_two_names_share_a_place_only_within_one_subscription(pg_db, mark, taken):  # noqa: F811
    for task_id in ("t1", "t2"):
        await _card(pg_db, task_id, ())
    first, second = _Member(), _Member(SECOND, "claude-2", mark)
    assert sorted(await asyncio.gather(
        _process(pg_db, "t1", first, second), _process(pg_db, "t2", second, first))) == taken


@pytest.mark.asyncio
async def test_open_marks_hold_places_and_ended_runs_are_listed(pg_db):  # noqa: F811
    for task_id, (steps, _) in CASES.items():
        await _card(pg_db, task_id, steps)
    load = await read_load(datetime.now(UTC) - timedelta(minutes=30))
    assert load.held == (BROKER,) * sum(is_open for _, is_open in CASES.values())
    assert load.resumable == {BROKER}
    ended = sum(state in ("settled", "checked") for steps, _ in CASES.values() for state, _ in steps)
    assert [who for who, _ in load.finished] == [BROKER] * ended


@pytest.mark.asyncio
async def test_accept_inside_the_admission_does_not_wait_for_itself(pg_db, monkeypatch):  # noqa: F811
    """accept берёт блокировку файлов (OFFICE_PM_BATCHES) в своей сессии, пока допуск держит свою."""
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    handle = await ready_executor(BROKER)
    await set_policy(pg_db, [BROKER])
    await _card(pg_db, "t1", ())
    offer = await offered(pg_db, "t1")
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")

    async def _plenty(*_args):  # сам остаток проверяет test_office_batch_quota_pg.py
        return Left(9, "reserve")

    monkeypatch.setattr("vera_shared.office.batch_quota.cards_left", _plenty)
    me = _Member()
    async with asyncio.timeout(20), _board(me).admission(me) as room:
        assert room.fresh
        accepted = await accept_offer(handle, offer, BROKER)
    assert accepted.task_id == "t1"
    assert (await read_load(datetime.now(UTC))).cards == {("main", "t1"): BROKER}
