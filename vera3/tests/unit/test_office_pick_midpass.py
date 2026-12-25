"""Проход диспетчера со снимком реестра видит то, что изменилось внутри прохода: два исполнителя
на один слот, две карточки; после первого предложения исполнитель взял карточку или ушёл."""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import PATH, REPO, prove_access  # noqa: E402
from office_e4_synthetic import open_task, ready_executor, set_policy  # noqa: E402
from vera_shared.db.models_office_offers import OfficeOfferRow  # noqa: E402
from vera_shared.db.models_office_registry import OfficeExecutorRow  # noqa: E402
from vera_shared.db.models_room import RoomTaskRow  # noqa: E402
from vera_shared.office.dispatch import (  # noqa: E402
    live,
    retry,
    shadow,
    shadow_repo,
)
from vera_shared.office.dispatch.accept import (  # noqa: E402
    office_accept,
    office_decline,
)
from vera_shared.office.dispatch.wiring import pick_router  # noqa: E402
from vera_shared.office.registry import registry_repo  # noqa: E402
from vera_shared.office.registry.access_workspaces_service import (  # noqa: E402
    WorkspaceGrant,
    register_workspace,
)
from vera_shared.timeutil import utc_naive_now  # noqa: E402

pytestmark = pytest.mark.asyncio
CHANGES = ("busy", "gone")


async def _two_executors(db, monkeypatch, principal: str) -> dict[str, str]:
    """executor_id → handle; у каждого один слот и доказанный доступ."""
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{principal}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 10.0)
    await set_policy(db, [principal])
    await register_workspace(WorkspaceGrant("ws-office", "main", "Office", REPO, principal,
                                            "acer", PATH), by="dima", reason="тест")
    handles = [await ready_executor(principal, max_parallel=1) for _ in range(2)]
    await prove_access(db)
    for task_id in ("t1", "t2"):
        await open_task(db, task_id)
    return {handle.split("~")[0]: handle for handle in handles}


async def _leave(db, executor_id: str) -> None:
    async with db() as s:
        await s.execute(update(OfficeExecutorRow).where(
            OfficeExecutorRow.executor_id == executor_id).values(status="offline", ready_until=None))
        await s.commit()


async def _offer(db, task_id: str) -> OfficeOfferRow:
    async with db() as s:
        return (await s.scalars(select(OfficeOfferRow).where(
            OfficeOfferRow.task_id == task_id))).one()


def _whole_reads(monkeypatch) -> list[str]:
    reads, real = [], registry_repo.pick_executors

    async def counted(*args):
        reads.append("registry")
        return await real(*args)

    monkeypatch.setattr(registry_repo, "pick_executors", counted)
    return reads


def _change_after_first(db, monkeypatch, module, name: str, principal: str,
                        handles: dict[str, str], change: str) -> list[str]:
    """Сразу после первой карточки прохода её получатель принимает офер или отказывается и уходит."""
    real, first = getattr(module, name), []

    async def step(router, room, task_id):
        sent = await real(router, room, task_id)
        if not first:
            offer = await _offer(db, task_id)
            first.append(offer.executor_id)
            answer = office_accept if change == "busy" else office_decline
            args = () if change == "busy" else ("quota",)
            await answer(principal, handles[offer.executor_id], offer.offer_id, offer.offer_epoch,
                         *args)
            if change == "gone":
                await _leave(db, offer.executor_id)
        return sent

    monkeypatch.setattr(module, name, step)
    return first


@pytest.mark.parametrize("change", CHANGES)
async def test_live_pass_offers_the_next_card_to_the_free_one(sqlite_db, monkeypatch, change):
    handles = await _two_executors(sqlite_db, monkeypatch, "claude")
    first = _change_after_first(sqlite_db, monkeypatch, live, "offer_due", "claude", handles, change)
    reads = _whole_reads(monkeypatch)
    assert await live.live_pass(pick_router()) == 2
    assert {first[0], (await _offer(sqlite_db, "t2")).executor_id} == set(handles)
    assert reads == ["registry"]


@pytest.mark.parametrize("change", CHANGES)
async def test_retry_pass_offers_the_next_card_to_the_free_one(sqlite_db, monkeypatch, change):
    monkeypatch.setenv("OFFICE_OFFER_MISSED", "on")
    monkeypatch.setattr(retry, "RETRY_BUDGET_S", 60.0)
    monkeypatch.setattr(retry, "_seen", {})
    handles = await _two_executors(sqlite_db, monkeypatch, "broker-claude")
    async with sqlite_db() as s:  # первые раунды карточек прошли без предложения
        await s.execute(update(RoomTaskRow).values(
            created_at=utc_naive_now() - timedelta(seconds=30)))
        await s.commit()
    first = _change_after_first(sqlite_db, monkeypatch, retry, "retry_due", "broker-claude",
                                handles, change)
    reads = _whole_reads(monkeypatch)
    assert await retry.retry_pass(pick_router()) == 2
    assert {first[0], (await _offer(sqlite_db, "t2")).executor_id} == set(handles)
    assert reads == ["registry"]


@pytest.mark.parametrize("one_snapshot", [True, False])
async def test_shadow_pass_records_the_same_with_one_registry_read(sqlite_db, monkeypatch,
                                                                   one_snapshot):
    """Ответы тени со снимком и без него одинаковы, в том числе когда исполнитель ушёл между карточками."""
    from contextlib import nullcontext

    if not one_snapshot:
        monkeypatch.setattr(shadow, "pass_snapshot", lambda router: nullcontext())
    handles = await _two_executors(sqlite_db, monkeypatch, "claude")
    recorded: list[dict] = []

    async def record(s, **values):  # запись тени — только PostgreSQL (ON CONFLICT по имени)
        recorded.append(values)
        if len(recorded) == 1:
            await _leave(sqlite_db, values["executor_ids"][0])
        return True

    monkeypatch.setattr(shadow_repo, "record", record)
    reads = _whole_reads(monkeypatch)
    assert await shadow.shadow_pass(pick_router()) == 2
    ranked = sorted(handles)
    assert [(r["task_id"], r["reason"], r["executor_ids"]) for r in recorded] == [
        ("t1", "picked", ranked), ("t2", "picked", ranked[1:])]
    assert len(reads) == (1 if one_snapshot else 2)


@pytest.mark.parametrize("change", ["disabled", "epoch", "paused", "quota"])
async def test_snapshot_follows_every_state_of_the_executor(sqlite_db, monkeypatch, change):
    from datetime import UTC, datetime

    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    handles = await _two_executors(sqlite_db, monkeypatch, "claude")
    router, now, (left, stays) = pick_router(), datetime.now(UTC), sorted(handles)
    with router.pass_scope():
        assert (await router.choose("Office", now)).ranked == (left, stays)
        values = {"disabled": {"status": "disabled"}, "epoch": {"epoch": 2},
                  "paused": {"paused_until": utc_naive_now() + timedelta(hours=1)},
                  "quota": {"quota_state": "exhausted"}}[change]
        async with sqlite_db() as s:
            await s.execute(update(OfficeExecutorRow).where(
                OfficeExecutorRow.executor_id == left).values(**values))
            if change == "epoch":  # новая сессия того же экземпляра уже готова, доступ ещё не доказан
                await s.execute(update(RoomLeaseInstanceRow).where(
                    RoomLeaseInstanceRow.instance_id == left).values(epoch=2))
            await s.commit()
        assert (await router.choose("Office", now)).ranked == (stays,)
