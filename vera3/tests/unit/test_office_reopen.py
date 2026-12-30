"""E4 на SQLite: задача, принятая по оферу и возвращённая в open, получает новую эпоху
и новый раунд; старый офер и повтор его Accepted не действуют; без возврата в open
(done, blocked, просроченная аренда в in_progress) эпоха не сдвигается."""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import (  # noqa: E402
    accept_offer,
    open_task,
    ready_executor,
    router,
    set_policy,
)
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.ports.executor import OfferLost  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture
def canary(monkeypatch):
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")


async def _offers(db) -> list[tuple[int, int, str]]:
    from vera_shared.db.models_office_offers import OfficeOfferRow

    async with db() as s:
        rows = (await s.execute(select(OfficeOfferRow.offer_epoch, OfficeOfferRow.round,
                                       OfficeOfferRow.state)
                                .order_by(OfficeOfferRow.sent_at))).all()
    return [tuple(r) for r in rows]


async def _accepted(db, *handles: str):
    """Принимает выданный офер тем экземпляром, которому он адресован."""
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.office.dispatch import live

    assert await live.live_pass(router()) == 1
    async with db() as s:
        offer = (await s.execute(select(OfficeOfferRow).where(OfficeOfferRow.state == "sent"))
                 ).scalar_one()
    handle = next(h for h in handles if h.split("~")[0] == offer.executor_id)
    return offer, handle, await accept_offer(handle, offer)


async def _two() -> tuple[str, str]:
    return await ready_executor(max_parallel=2), await ready_executor(max_parallel=2)


@pytest.mark.parametrize("mode", ["automatic", "manual", "paused"])
async def test_pm_return_after_direct_claim_restarts_overdue_offer_window(sqlite_db, canary, mode):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.pm_recovery import recover
    from vera_shared.room import tasks
    from vera_shared.room.owner_task_actions import snooze_by_owner
    from vera_shared.room.task_attention import attention_map
    from vera_shared.timeutil import utc_naive_now

    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    assert await live.live_pass(router()) == 1
    # A direct claim leaves no accepted offer for the dispatcher to detect later.
    await tasks.claim(room="main", task_id="t1", agent="claude", instance=handle, lease_seconds=900)
    now = utc_naive_now()
    if mode == "paused":
        await snooze_by_owner(room="main", task_id="t1", reason="later", span=timedelta(hours=1))
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "t1"), with_for_update=True)
        original = await db.scalar(select(OfficeOfferRow))
        original.sent_at = now - timedelta(hours=2)
        original.expires_at = original.sent_at + timedelta(seconds=5)
        (await db.get(OfficeExecutorRow, original.executor_id)).status = "offline"
        row.created_at = now - timedelta(hours=2)
        row.lease_until = now - timedelta(minutes=1)
        row.auto_pickup = mode != "manual"
        await db.flush()
        label = (await attention_map(db, [row], now))["main", "t1"]
        assert bool(await recover(db, row, label, now, disconnected=True)) == (mode != "paused")
    if mode == "automatic":
        replacement = await ready_executor()
        offer, holder, result = await _accepted(sqlite_db, replacement)
        assert (offer.offer_epoch, offer.round, holder) == (2, 1, replacement)
        assert result.fencing_token == 2
        assert await live.live_pass(router()) == 0
    else:
        assert await live.live_pass(router()) == 0


async def _release(handle: str, fencing: int, status: str) -> None:
    from vera_shared.room import tasks

    await tasks.release(room="main", task_id="t1", agent="claude", fencing_token=fencing,
                        status=status, instance=handle)


async def test_released_to_open_gets_a_new_epoch_and_one_new_lease(sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live

    a, b = await _two()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    old, held, first = await _accepted(sqlite_db, a, b)
    await _release(held, first.fencing_token, "open")

    again, other, second = await _accepted(sqlite_db, a, b)
    assert (again.offer_epoch, again.round) == (2, 1) and other != held
    assert second.fencing_token == first.fencing_token + 1
    assert await live.offer_due(router(), "main", "t1") == 0
    with pytest.raises(OfferLost):
        await accept_offer(held, old)
    assert await _offers(sqlite_db) == [(1, 1, "accepted"), (2, 1, "accepted")]
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
    assert (task.lease_holder, task.fencing_token) == ("claude", second.fencing_token)


async def test_two_passes_after_reopen_advance_the_epoch_once(sqlite_db, canary) -> None:
    from vera_shared.office.dispatch import live

    a, b = await _two()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    _, held, first = await _accepted(sqlite_db, a, b)
    await _release(held, first.fencing_token, "open")
    assert await live.live_pass(router()) == 1
    assert await live.live_pass(router()) == 0
    assert await _offers(sqlite_db) == [(1, 1, "accepted"), (2, 1, "sent")]


@pytest.mark.parametrize("status", ["done", "blocked"])
async def test_release_not_to_open_keeps_the_epoch(sqlite_db, canary, status: str) -> None:
    from vera_shared.office.dispatch import live, offers_repo

    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    offer, _, first = await _accepted(sqlite_db, handle)
    await _release(handle, first.fencing_token, status)
    assert await live.offer_due(router(), "main", "t1") == 0
    assert await _offers(sqlite_db) == [(offer.offer_epoch, offer.round, "accepted")]
    async with sqlite_db() as s:
        assert await offers_repo.dispatch_epoch(s, "main", "t1", create=False) == offer.offer_epoch


async def test_expired_lease_in_progress_is_not_a_reopen(sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live

    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    await _accepted(sqlite_db, handle)
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.lease_until -= timedelta(hours=2)
        await s.commit()
    assert await live.live_pass(router()) == 0
    assert await _offers(sqlite_db) == [(1, 1, "accepted")]


async def test_a_task_older_than_the_window_is_reoffered_after_release(sqlite_db,
                                                                       canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow

    a, b = await _two()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    _, held, first = await _accepted(sqlite_db, a, b)
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).created_at -= timedelta(hours=3)
        await s.commit()
    await _release(held, first.fencing_token, "open")
    again, _, _ = await _accepted(sqlite_db, a, b)
    assert (again.offer_epoch, again.round) == (2, 1)


async def test_the_executor_that_returned_the_task_is_not_offered_it_again(sqlite_db,
                                                                          canary) -> None:
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
    from vera_shared.office.dispatch import live

    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    _, _, first = await _accepted(sqlite_db, handle)
    await _release(handle, first.fencing_token, "open")
    assert await live.live_pass(router()) == 0
    assert await live.live_pass(router()) == 0
    async with sqlite_db() as s:
        assert (await s.get(OfficeTaskDispatchRow, ("main", "t1"))).offer_epoch == 2
    assert await _offers(sqlite_db) == [(1, 1, "accepted")]
