"""O1 → E4 through production wiring, including actual workspace proofs and CAS."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import PATH, REPO, answer  # noqa: E402
from office_e4_synthetic import open_task, ready_executor, set_policy  # noqa: E402
from vera_shared.db.models_office_offers import OfficeOfferRow  # noqa: E402
from vera_shared.db.models_office_registry import OfficeExecutorRow  # noqa: E402
from vera_shared.db.models_room import RoomTaskRow  # noqa: E402
from vera_shared.office.dispatch import live  # noqa: E402
from vera_shared.office.dispatch.accept import office_accept  # noqa: E402
from vera_shared.office.dispatch.wiring import pick_router  # noqa: E402
from vera_shared.office.ports.executor import NotAllowed, OfferLost  # noqa: E402
from vera_shared.office.registry.access_probes import PgAccessProbes  # noqa: E402
from vera_shared.office.registry.access_workspaces_service import (  # noqa: E402
    WorkspaceGrant,
    register_workspace,
    revoke_workspace,
)
from vera_shared.room import tasks  # noqa: E402
from vera_shared.timeutil import utc_naive_now  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def canary(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    await set_policy(sqlite_db, ["claude"])
    await register_workspace(
        WorkspaceGrant("ws-office", "main", "Office", REPO, "claude", "acer", PATH),
        by="dima", reason="synthetic E4",
    )
    await open_task(sqlite_db, "t1")
    return pick_router()


async def _proof(handle):
    now = datetime.now(UTC)
    probes = PgAccessProbes("main")
    probe = await probes.issue("claude", handle, "ws-office", "Office", now)
    await probes.answer("claude", handle, answer(probe), now)


async def _sent(db):
    async with db() as s:
        return (await s.scalars(select(OfficeOfferRow).where(OfficeOfferRow.state == "sent"))).one()


async def _accept(handle, offer):
    return await office_accept("claude", handle, offer.offer_id, offer.offer_epoch)


async def test_real_pick_recovery_preserves_one_lease_and_fences_old_executor(sqlite_db, canary):
    first = await ready_executor()
    assert await live.live_pass(canary) == 0
    await _proof(first)
    assert await live.live_pass(canary) == 1
    offer = await _sent(sqlite_db)
    held = await _accept(first, offer)
    assert await _accept(first, offer) == held
    other = await ready_executor()
    await _proof(other)
    assert await live.live_pass(canary) == 0
    await tasks.release(room="main", task_id="t1", agent="claude", instance=first,
                        fencing_token=held.fencing_token, status="open")
    assert await live.live_pass(canary) == 1
    next_offer = await _sent(sqlite_db)
    assert next_offer.offer_epoch == offer.offer_epoch + 1
    assert next_offer.executor_id == other.split("~")[0]
    with pytest.raises(OfferLost):
        await _accept(first, offer)
    assert (await _accept(other, next_offer)).fencing_token == held.fencing_token + 1


@pytest.mark.parametrize("change", ["manual", "dependency", "waiting", "handoff", "workspace", "quota"])
async def test_real_pick_rechecks_before_accept(sqlite_db, canary, change):
    handle = await ready_executor()
    await _proof(handle)
    assert await live.live_pass(canary) == 1
    offer = await _sent(sqlite_db)
    if change == "workspace":
        await revoke_workspace("ws-office", by="dima", reason="test")
    else:
        async with sqlite_db() as s:
            task = await s.get(RoomTaskRow, ("main", "t1"))
            if change == "manual":
                task.auto_pickup = False
            elif change == "dependency":
                task.depends_on = ["unresolved"]
            elif change == "waiting":
                task.waiting_until = utc_naive_now() + timedelta(hours=1)
            elif change == "handoff":
                task.pending_handoff_to = "dot"
            else:
                executor = await s.get(OfficeExecutorRow, offer.executor_id)
                executor.limits = [{"percent_used": 100}]
            await s.commit()
    with pytest.raises(NotAllowed if change in ("workspace", "quota") else OfferLost):
        await _accept(handle, offer)
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        assert (task.lease_holder, task.fencing_token) == (None, 0)
        if change not in ("workspace", "quota"):
            assert not await live.reopen_offer(
                s, task, utc_naive_now() + timedelta(seconds=30),
                previous_epoch=offer.offer_epoch, ranked=("another",),
            )


async def test_unrelated_project_cannot_use_up_live_batch(sqlite_db, canary, monkeypatch):
    await _proof(await ready_executor())
    monkeypatch.setattr(live, "BATCH", 1)
    await open_task(sqlite_db, "earlier")
    async with sqlite_db() as s:
        earlier = await s.get(RoomTaskRow, ("main", "earlier"))
        earlier.project = "Other"
        earlier.created_at -= timedelta(seconds=1)
        await s.commit()
    assert await live.live_pass(canary) == 1
    assert (await _sent(sqlite_db)).task_id == "t1"
