"""Допуск прогонов серверных исполнителей при OFFICE_BROKER_AUTOSCALE=on: резерв — аренда карточки
и незакрытый след прогона. Гонка двух исполнителей одной учётки, отказ, конец прогона, рестарт."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import SyntheticAccess, open_task, router, set_policy
from sqlalchemy import select, update
from test_office_broker_executor import MODEL, _row, env  # noqa: F401
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch import live
from vera_shared.office.executors import (
    broker_intake,
    broker_scale_cli,
    broker_submit,
)
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.broker_scale_host import HostSample
from vera_shared.office.executors.broker_scale_settings import ScaleSettings
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import watchdog
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
FIRST, SECOND = "broker-claude", "broker-claude2"
MARK, OTHER = "a1" * 8, "b2" * 8


@pytest.fixture
def pickup(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{FIRST}:primary,{SECOND}:primary")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "")
    monkeypatch.setattr(broker_intake, "PICK_EVERY_S", 0.0)


def _measured(used5: float, ago: timedelta = timedelta(0), *, name: str = "owner",
              mark: str | None = MARK) -> BrokerAccount:
    now = datetime.now(UTC)
    at = (now - ago).isoformat()
    return BrokerAccount(name, "Max", (
        BrokerQuotaWindow("5h", used5, (now + timedelta(hours=2)).isoformat(), at),
        BrokerQuotaWindow("week", 10.0, (now + timedelta(days=3)).isoformat(), at)),
        fingerprint=mark)


def _samples(avail: float, psi: float = 0.5) -> list[HostSample]:
    now = datetime.now(UTC)
    return [HostSample(now - timedelta(minutes=m), 16, 64000, avail, 4095, 500, psi)
            for m in (6, 3, 0)]


def _board(*, avail: float = 60000, psi: float = 0.5) -> ScaleBoard:
    board = ScaleBoard(ScaleSettings(mode="on"), sampler=lambda: None)
    for sample in _samples(avail, psi):
        board.history.add(sample)
    return board


async def _join(board: ScaleBoard, broker: FakeBroker, principal: str = FIRST,
                name: str = "owner") -> BrokerExecutor:
    (worker,) = parse_workers(f"{principal}=claude:{MODEL}@{name}")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess(), board=board)
    board.join(ex)
    await board.refresh(force=True)
    await ex.register()
    await ex.tick()
    await ex.tick()
    return ex


async def _pair(db, board: ScaleBoard, broker: FakeBroker, *cards: str) -> list[BrokerExecutor]:
    pair = [await _join(board, broker, principal) for principal in (FIRST, SECOND)]
    await set_policy(db, [FIRST, SECOND])
    for card in cards:
        await open_task(db, card)
    return pair


async def _claims(db) -> Counter[str]:
    async with db() as s:
        return Counter(await s.scalars(select(RoomTaskEventRow.task_id).where(
            RoomTaskEventRow.kind == "claimed")))


async def test_two_executors_share_one_last_host_slot(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(85.0)  # после одного прогона остаётся ровно 5 %
    pair = await _pair(sqlite_db, _board(avail=1600), broker, "t1", "t2")
    taken = await asyncio.gather(*(ex._pick() for ex in pair))
    assert sorted(taken, key=str) == [None, "accepted"]
    assert len(broker.submitted) == 1 and sum((await _claims(sqlite_db)).values()) == 1


async def _aliases(db, *marks: str | None) -> tuple[list[FakeBroker], list[BrokerExecutor]]:
    """Два имени учётки с низким остатком, который не ограничивает допуск в Офисе."""
    board, brokers, pair = _board(), [], []
    for principal, name, mark in zip((FIRST, SECOND), ("owner", "claude-2"), marks, strict=True):
        broker = FakeBroker()
        broker.account = _measured(85.0, name=name, mark=mark)
        brokers.append(broker)
        pair.append(await _join(board, broker, principal, name))
    await set_policy(db, [FIRST, SECOND])
    for card in ("t1", "t2"):
        await open_task(db, card)
    return brokers, pair


async def test_two_names_of_one_subscription_can_use_free_host_slots(sqlite_db, pickup) -> None:
    brokers, pair = await _aliases(sqlite_db, MARK, MARK)
    taken = await asyncio.gather(*(ex._pick() for ex in pair))
    assert sorted(taken, key=str) == ["accepted", "accepted"]
    assert sum(len(broker.submitted) for broker in brokers) == 2


@pytest.mark.parametrize(("second", "taken"), [(OTHER, "accepted"), (None, "accepted")])
async def test_unknown_subscription_does_not_refuse_free_host_slots(
        sqlite_db, pickup, second, taken) -> None:
    _, (first, other) = await _aliases(sqlite_db, MARK, second)
    assert await first._pick() == "accepted"
    assert await other._pick() == taken


async def test_one_card_is_leased_once_when_both_have_room(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    pair = await _pair(sqlite_db, _board(), broker, "t1")
    await asyncio.gather(*(ex._pick() for ex in pair))
    assert await _claims(sqlite_db) == {"t1": 1} and len(broker.submitted) == 1


async def test_a_refused_run_gives_its_place_back(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(80.0)
    first, second = await _pair(sqlite_db, _board(), broker, "t1")
    broker.refuse_submit = "busy"
    assert await first._pick() == "refused:busy"
    broker.refuse_submit = None
    assert await second._pick() == "accepted"
    assert len(broker.submitted) == 1


@pytest.mark.parametrize("end", ["run.failed", "run.completed"])
async def test_an_ended_run_frees_the_host_without_a_new_quota_measurement(
        sqlite_db, pickup, end) -> None:
    broker, board = FakeBroker(), _board(avail=1600)  # сервер вмещает один прогон
    broker.account = _measured(75.1, timedelta(minutes=1))
    first, second = await _pair(sqlite_db, board, broker, "t1", "t2")
    assert await first._pick() == "accepted"
    assert await second._pick() is None and not second.runs  # место на сервере занято
    broker.emit(101, end, error_class="tool_error", message="m", final_text="ok")
    await first.pump()
    assert not first.runs
    assert await second._pick() == "accepted"


async def _revoke() -> None:
    await set_project_grants(room="main", project="Office", principals=[SECOND],
                             changed_by="test", reason="допуск снят")


@pytest.mark.parametrize("change", [
    {"account": _measured(95.0)}, {"account": None}, {"account": _measured(20.0, mark=None)},
    {"enabled": False}, {"free": 0}, {"projects": frozenset()},
    {"capacity_refusal": "not_allowed"}, {"down": True}, None])
async def test_capacity_or_access_change_stops_the_run_but_quota_change_does_not(
        sqlite_db, pickup, monkeypatch, change) -> None:
    """change None — у исполнителя сняли допуск к проекту."""
    broker = FakeBroker()
    broker.account = _measured(20.0)
    ex = await _join(_board(), broker)
    await set_policy(sqlite_db, [FIRST])
    await open_task(sqlite_db, "t1")
    assert await ex._pick() == "accepted"
    await ex.tick()  # объявляет место для второго прогона
    await open_task(sqlite_db, "t2")
    policy = broker_submit.load_policy

    async def changed_meanwhile(*args):
        if change is None:
            await _revoke()
        for name, value in (change or {}).items():
            setattr(broker, name, value)
        return await policy(*args)

    monkeypatch.setattr(broker_submit, "load_policy", changed_meanwhile)
    if change is not None and set(change) == {"account"}:
        assert await ex._pick() == "accepted"
        assert len(broker.submitted) == 2
        return
    assert await ex._pick() == "no_room"
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t2"))
    assert (task.status, task.lease_holder, len(broker.submitted)) == ("open", None, 1)
    assert list(ex.runs) == [("main", "t1")] and not broker.cancelled  # идущий прогон не тронут


async def _crashed(db, broker: FakeBroker) -> None:
    ex = await _join(_board(), broker)
    await set_policy(db, [FIRST])
    await open_task(db, "t1")
    assert await ex._pick() == "accepted"
    async with db() as s:  # процесс умер, не освободив карточку
        await s.execute(update(OfficeExecutorRow).values(status="offline"))
    assert await watchdog.check_task("main", "t1", utc_naive_now() + timedelta(hours=6))
    await open_task(db, "t2")


async def test_restart_keeps_the_place_of_a_live_run(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    await _crashed(sqlite_db, broker)
    board = _board(avail=1600)
    ex = await _join(board, broker)
    assert board.load is not None and board.load.held == (FIRST,)
    assert ex.runs[("main", "t1")].run_id == 101  # прогон найден по следу и доводится
    await ex.tick()
    assert len(broker.submitted) == 1  # второй карточке места нет
    assert (await _row(sqlite_db, RoomTaskRow, ("main", "t2"))).status == "open"


async def test_restart_with_unknown_quota_finishes_the_old_run_and_can_start_new_work(
        sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    await _crashed(sqlite_db, broker)
    broker.emit(101, "run.failed", error_class="tool_error", message="m")
    broker.account = None
    ex = await _join(_board(), broker)
    await ex.tick()
    assert len(broker.submitted) > 1
    assert all(run.run_id != 101 for run in ex.runs.values())


async def _offer(db, broker: FakeBroker, board: ScaleBoard, monkeypatch) -> BrokerExecutor:
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    ex = await _join(board, broker)
    await set_policy(db, [FIRST])
    await open_task(db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    return ex


async def _offer_state(db) -> str:
    async with db() as s:
        return await s.scalar(select(OfficeOfferRow.state))


async def test_an_offer_is_taken_while_there_is_room(sqlite_db, pickup, monkeypatch) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    ex = await _offer(sqlite_db, broker, _board(), monkeypatch)
    await ex.tick()
    assert len(broker.submitted) == 1 and await _offer_state(sqlite_db) == "accepted"


async def test_an_offer_is_declined_when_the_room_is_gone(sqlite_db, pickup, monkeypatch) -> None:
    broker, board = FakeBroker(), _board()
    broker.account = _measured(20.0)
    ex = await _offer(sqlite_db, broker, board, monkeypatch)
    for sample in _samples(60000, psi=25.0):  # давление памяти появилось после офера
        board.history.add(sample)
    await ex.tick()
    assert not broker.submitted and await _offer_state(sqlite_db) == "declined"
    assert not await _claims(sqlite_db)


async def test_without_room_the_executor_claims_no_projects(sqlite_db, pickup) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    ex = await _join(_board(psi=25.0), broker)
    row = await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)
    assert (row.projects_available, row.max_parallel) == ([], 1)  # в базе ноль не бывает


async def test_cli_prints_the_plan_and_changes_nothing(sqlite_db, pickup, monkeypatch) -> None:
    broker = FakeBroker()
    broker.account = _measured(20.0)
    samples = iter(_samples(60000))
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{FIRST}=claude:{MODEL}@owner")
    monkeypatch.setattr(broker_scale_cli, "HttpBrokerJobs", lambda: broker)
    monkeypatch.setattr(broker_scale_cli, "read_host", lambda: next(samples))
    await open_task(sqlite_db, "t1")
    lines = await broker_scale_cli.report(3, 0.0)
    assert lines[0].startswith("режим off; потолок 4")
    assert lines[1].startswith("очередь: office 1;")
    assert lines[2].startswith(f"{FIRST} (учётка claude/owner, /n=1, занято 0): N=1, новых 1: ")
    assert not broker.submitted and not await _claims(sqlite_db)


async def test_broker_quota_refusal_leaves_the_card_for_another_executor(sqlite_db, pickup) -> None:
    brokers, (first, second) = await _aliases(sqlite_db, MARK, OTHER)
    brokers[0].refuse_submit = "quota"
    assert await first._pick() == "refused:quota"
    assert await second._pick() == "accepted"
    assert len(brokers[1].submitted) == 1
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert task.lease_holder == SECOND
