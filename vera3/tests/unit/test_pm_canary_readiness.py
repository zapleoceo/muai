"""A server can keep listening on v2 long after the last Room observation."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select
from test_office_broker_access import WORKSPACE
from test_office_broker_executor import PRINCIPAL, env  # noqa: F401
from test_pm_canary_delivery import KEY, _setup, _step
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_executor_profiles
from vera_shared.office.dispatch import accept
from vera_shared.office.registry import probing
from vera_shared.office.registry.access_workspaces_service import revoke_workspace
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("env")]


async def _aged(sqlite_db, report: bool):
    holder = await _setup(sqlite_db)
    ident = holder.instance_id
    async with sqlite_db() as db:
        now = utc_naive_now()
        inst = await db.get(Instance, ident)
        inst.last_seen_at = now - timedelta(minutes=20)
        reg = await db.get(Reg, ident)
        reg.ready_until = now + timedelta(seconds=45)
        await db.execute(delete(Report).where(Report.executor_id == ident))
        if report:
            db.add(Report(executor_id=ident, at=now - timedelta(minutes=35),
                          body={"model": reg.model}))
        await db.commit()
    assert (await probing.office_wait(PRINCIPAL, holder.instance))["status"] == "ready"
    async with sqlite_db() as db:
        assert (await db.get(Instance, ident)).last_seen_at == inst.last_seen_at
        assert (await db.get(Reg, ident)).ready_until > now + timedelta(seconds=45)
    return holder


@pytest.mark.parametrize("report", [False, True])
async def test_office_wait_alone_keeps_a_verified_server_reachable(sqlite_db, report):
    holder = await _aged(sqlite_db, report)
    await _step(sqlite_db)
    offer, = (await probing.office_wait(PRINCIPAL, holder.instance))["offers"]
    accepted = await accept.office_accept(
        PRINCIPAL, holder.instance, offer["offer_id"], offer["offer_epoch"]
    )
    assert accepted.task_id == KEY and accepted.fencing_token == 1
    async with sqlite_db() as db:
        current = await pm_executor_profiles.profiles(db, utc_naive_now(), unknown=True)
        assert current[holder.instance_id][2] is None  # no revival of the stale model


@pytest.mark.parametrize("reason", ["expired", "epoch", "principal", "human", "quota", "revoked"])
async def test_stale_room_cannot_bypass_identity_readiness_or_access(sqlite_db, reason):
    holder = await _aged(sqlite_db, True)
    if reason == "revoked":
        await revoke_workspace(WORKSPACE, by="owner", reason="test")
    async with sqlite_db() as db:
        reg = await db.get(Reg, holder.instance_id)
        if reason == "expired":
            reg.ready_until = utc_naive_now() - timedelta(seconds=1)
        elif reason == "epoch":
            reg.epoch += 1
        elif reason == "principal":
            reg.principal = "broker-different"
        elif reason == "human":
            inst = await db.get(Instance, holder.instance_id)
            inst.principal = reg.principal = "dot"
        elif reason == "quota":
            reg.quota_state = "exhausted"
        await db.commit()
    await _step(sqlite_db)
    async with sqlite_db() as db:
        if reason != "revoked":
            current = await pm_executor_profiles.profiles(db, utc_naive_now(), unknown=True)
            assert holder.instance_id not in current
        assert not await db.scalar(select(Offer.offer_id).where(Offer.task_id == KEY))
