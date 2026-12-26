"""Time without quota does not use up the wait of a card, and its offer goes out by itself when the quota is back."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from office_e4_synthetic import SyntheticAccess, open_task, router
from sqlalchemy import select, update
from test_office_broker_executor import (  # noqa: F401
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from test_office_broker_retry import KEY, _age, _due, _events, _offers
from test_office_offer_quota import quota  # noqa: F401
from vera_shared.db.models_office_routing import OfficeProjectGrantRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import pm_executor_selection
from vera_shared.office.batch_quota import UNKNOWN, Left
from vera_shared.office.dispatch import live, quota_waits, retry, retry_repo
from vera_shared.office.dispatch.waits_repo import holder_waits
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.waiting_cards import NO_SERVER_QUOTA, _reason
from vera_shared.room import task_progress, task_wait, tasks

pytestmark = pytest.mark.asyncio
EMPTY = [Left(0, "reserve"), Left(0, "shared"), UNKNOWN]


async def _refused_once(db, reason: str = "quota"):
    """The executor had the offer and gave it back for a reason that passes."""
    broker = FakeBroker()
    ex = await _ready(db, broker)
    broker.capacity_refusal = reason
    await _offered(db, ex)
    broker.capacity_refusal = None
    ex._claim_at = 0.0
    await ex.tick()
    await _due(db)
    return ex


async def _waits(db) -> list[bool]:
    return [data["waits"] for data in await _events(db, "watchdog_action", action=retry_repo.NO_QUOTA)]


async def _why(db) -> str | None:
    async with db() as s:
        return await _reason(s, await s.get(RoomTaskRow, KEY), False)


@pytest.mark.parametrize("left", EMPTY, ids=lambda left: left.why)
async def test_two_days_without_quota_do_not_stop_the_offers(sqlite_db, env, quota, left) -> None:  # noqa: F811
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = left
    for _ in range(4):
        assert await retry.retry_pass(router()) == 0
        await _age(sqlite_db, timedelta(hours=12))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True]  # one entry for the whole time, not one a pass
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    assert await _why(sqlite_db) == NO_SERVER_QUOTA
    async with sqlite_db() as s:
        text = await s.scalar(select(RoomTaskEventRow.text).where(RoomTaskEventRow.text == quota_waits.STARTED))
    assert "запаса подписки" in text
    quota.clear()
    assert await retry.retry_pass(router()) == 1
    assert [offer.state for offer in await _offers(sqlite_db)] == ["declined", "sent"]
    assert await _why(sqlite_db) != NO_SERVER_QUOTA


async def test_a_day_without_an_executor_still_ends_the_offers(sqlite_db, env, quota) -> None:  # noqa: F811
    """Only the time without quota is taken off. The rest of the wait runs as before."""
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    quota.clear()
    async with sqlite_db() as s:  # the quota is back, but the executor has no free project now
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True, False]
    await _age(sqlite_db, timedelta(hours=23))
    assert await retry.retry_pass(router()) == 0
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    await _age(sqlite_db, timedelta(hours=2))
    assert await retry.retry_pass(router()) == 0
    note = (await _row(sqlite_db, RoomTaskRow, KEY)).note
    assert note.startswith(retry_repo.GAVE_UP) and "нет уже 25 ч" in note and "времени без запаса подписки" in note


async def test_a_card_never_offered_for_lack_of_quota_gets_its_offer(sqlite_db, env, quota) -> None:  # noqa: F811
    """`OFFICE_OFFER_MISSED` is off: without the entry nobody would look at this card after its first rounds."""
    ex = await _ready(sqlite_db, FakeBroker())
    quota[ex.holder.instance_id] = UNKNOWN
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True] and not await _offers(sqlite_db)
    quota.clear()
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_quota_refusal_stays_queued_even_without_the_mode(sqlite_db, env, quota, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == []
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = ["office"]
    quota.clear()
    assert await retry.retry_pass(router()) == 1


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_nonquota_refusal_still_has_ordinary_offer_limit(sqlite_db, env, quota, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    ex = await _refused_once(sqlite_db, reason="disabled")
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note.startswith(retry_repo.GAVE_UP)


async def test_switched_off_the_open_time_ends(sqlite_db, env, quota, monkeypatch) -> None:  # noqa: F811
    ex = await _refused_once(sqlite_db)
    quota[ex.holder.instance_id] = UNKNOWN
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=30))
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    async with sqlite_db() as s:
        (await s.get(retry_repo.OfficeExecutorRow, ex.holder.instance_id)).projects_available = []
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True, False]


async def test_a_claim_ends_the_time_too(sqlite_db) -> None:
    start = datetime(2026, 12, 1)
    async with sqlite_db() as s:
        s.add(RoomTaskRow(room="main", task_id="t1", created_by="dima", status="open", fencing_token=0, paths=[]))
        for hour, kind, data in ((0, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": True}),
                                 (2, "claimed", None),
                                 (3, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": False}),
                                 (5, "watchdog_action", {"action": retry_repo.NO_QUOTA, "waits": True})):
            s.add(RoomTaskEventRow(room="main", task_id="t1", kind=kind, agent="dot", fencing_token=0,
                                   at=start + timedelta(hours=hour), data=data))
            await s.flush()
        assert await quota_waits.periods(s, "main", "t1") == (
            (start, start + timedelta(hours=2)), (start + timedelta(hours=5), quota_waits.OPEN))


async def _busy(ex, broker) -> None:
    broker.projects, ex._claim_at = frozenset(), 0.0
    await ex.tick()


@pytest.mark.parametrize("mode", ["off", "on"])
async def test_the_wait_of_a_holder_does_not_use_up_the_day(sqlite_db, env, quota, monkeypatch, mode) -> None:  # noqa: F811
    """Refused for a time, taken by a session, set to wait for 30 hours and given back: only the rest counts."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")  # the quota of the session is not the subject here
    ex = await _refused_once(sqlite_db)
    card = await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    held = {"room": "main", "task_id": "t1", "agent": "dot", "fencing_token": card["fencing_token"]}
    await task_wait.wait(**held, until_seconds=30 * 3600, reason="external dependency")
    await tasks.release(**held, status="open")
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    await _busy(ex, ex._broker)

    async def _later(**hours) -> str | None:
        await _age(sqlite_db, timedelta(**hours))
        async with sqlite_db() as s:
            row = await s.get(RoomTaskRow, KEY)
            if row.waiting_until:
                row.waiting_until -= timedelta(**hours)
        assert await retry.retry_pass(router()) == 0
        return (await _row(sqlite_db, RoomTaskRow, KEY)).note

    assert await _later(hours=30, minutes=1) is None
    assert await _later(hours=23) is None
    assert "нет уже 24 ч" in await _later(hours=1)


async def test_a_wait_given_up_with_a_block_counts_only_its_own_time(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    """Set to wait for seven days and given back blocked at once: the card is free again after the answer, the day runs."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    ex = await _refused_once(sqlite_db)
    card = await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    held = {"room": "main", "task_id": "t1", "agent": "dot", "fencing_token": card["fencing_token"]}
    await task_wait.wait(**held, until_seconds=7 * 86400, reason="external dependency")
    assert (await tasks.release(**held, status="blocked"))["waiting_until"] is None
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).status = "open"
        s.add(RoomTaskEventRow(room="main", task_id="t1", kind="unblocked", agent="office", source_kind="service",
                               fencing_token=card["fencing_token"], data={"requeue": "answer"}))
    await _busy(ex, ex._broker)
    await _age(sqlite_db, timedelta(hours=25))
    assert await retry.retry_pass(router()) == 0
    assert "нет уже 25 ч" in (await _row(sqlite_db, RoomTaskRow, KEY)).note


async def test_a_lifted_block_alone_does_not_end_the_wait(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    """The card keeps its time, nobody gets it before, so the journal must not call the wait over either."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    await _refused_once(sqlite_db)
    card = await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    held = {"room": "main", "task_id": "t1", "agent": "dot", "fencing_token": card["fencing_token"]}
    await task_wait.wait(**held, until_seconds=30 * 3600, reason="external dependency")
    for state in ("blocked", "unblocked"):
        await task_progress.set_state(**held, state=state, reason="the build")
    await tasks.release(**held, status="open")
    async with sqlite_db() as s:
        until = (await s.get(RoomTaskRow, KEY)).waiting_until
        ((_, end),) = await holder_waits(s, "main", "t1")
    assert until is not None and abs(until - end) < timedelta(seconds=2)


async def test_a_wait_ends_with_what_lifts_it(sqlite_db) -> None:
    start, hour = datetime(2026, 12, 1), timedelta(hours=1)
    async with sqlite_db() as s:
        s.add(RoomTaskRow(room="main", task_id="t1", created_by="dima", status="open", fencing_token=0, paths=[]))
        for at, kind, data in ((0, "waiting", {"until_seconds": 7200}), (1, "released", {"status": "open"}),
                               (5, "claimed", None), (6, "waiting", {"until_seconds": 36000}), (8, "progress", None),
                               (9, "waiting", {"until_seconds": 36000}),
                               (10, "watchdog_action", {"action": "pm_requeue"}),
                               (20, "waiting", {"until_seconds": 36000}), (21, "released", {"status": "blocked"}),
                               (22, "unblocked", None),
                               (40, "waiting", {"until_seconds": 36000, "decision_owner": "owner"}),
                               (41, "released", {"status": "blocked"}), (43, "wait_resolved", None)):
            s.add(RoomTaskEventRow(room="main", task_id="t1", kind=kind, agent="dot", fencing_token=0,
                                   at=start + at * hour, data=data))
            await s.flush()
        assert await holder_waits(s, "main", "t1") == tuple(
            (start + a * hour, start + b * hour) for a, b in ((0, 2), (6, 8), (9, 10), (20, 21), (40, 43)))


async def test_quota_of_an_executor_that_may_not_take_the_card_does_not_count(
        sqlite_db, env, quota, monkeypatch) -> None:  # noqa: F811
    """The other one has plenty, but this card is not for it: only the quota holds the card back."""
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "broker-claude:primary,broker-codex:primary")
    ex = await _refused_once(sqlite_db)
    (worker,) = parse_workers("broker-codex=codex:gpt-6.1-sol@acc-1")
    other = BrokerExecutor(worker, FakeBroker(), access=SyntheticAccess())
    await other.register()
    await other.tick()
    async with sqlite_db() as s:
        await s.execute(update(OfficeProjectGrantRow).values(principals=["broker-claude", "broker-codex"]))
    mine = ex.holder.instance_id

    async def _only_mine(_db, _task, _now, ranked):
        return tuple(ident for ident in ranked if ident == mine)

    monkeypatch.setattr(pm_executor_selection, "eligible", _only_mine)
    quota[mine] = UNKNOWN
    assert await retry.retry_pass(router()) == 0
    await _age(sqlite_db, timedelta(hours=25))
    assert await retry.retry_pass(router()) == 0
    assert await _waits(sqlite_db) == [True]
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None
    quota.clear()
    assert await retry.retry_pass(router()) == 1
