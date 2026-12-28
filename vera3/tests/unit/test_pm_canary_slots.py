"""Outstanding office_wait offers reserve capacity until answered or expired."""
from __future__ import annotations

from datetime import timedelta

import pytest
from test_office_broker_executor import PRINCIPAL, env  # noqa: F401
from test_pm_canary_delivery import _brief, _setup, _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.office import pm_owner_choice
from vera_shared.office.dispatch import accept
from vera_shared.office.registry import probing
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("env")]


async def test_legacy_brief_without_models_can_be_issued(sqlite_db):
    from test_pm_canary_delivery import KEY

    holder = await _setup(sqlite_db)
    async with sqlite_db() as db:
        pm = await db.get(Item, ("office_pm", KEY))
        pm.body = {key: value for key, value in pm.body.items() if key != "models"}
        await db.commit()
    await _step(sqlite_db)
    assert len((await probing.office_wait(PRINCIPAL, holder.instance))["offers"]) == 1
    async with sqlite_db() as db:
        pm = await db.get(Item, ("office_pm", KEY))
        assert pm.body["stage"] == pm_owner_choice.ISSUED
        assert pm.body["executor_reason"] is None


@pytest.mark.parametrize("slots", [1, 2])
async def test_pm_offers_reserve_capacity(sqlite_db, slots):
    holder = await _setup(sqlite_db)
    await _brief(sqlite_db, "second")
    await _brief(sqlite_db, "third")
    async with sqlite_db() as db:
        reg = await db.get(Reg, holder.instance_id)
        reg.max_parallel = slots
        await db.commit()
    await _step(sqlite_db)
    await _step(sqlite_db, "second")
    offers = (await probing.office_wait(PRINCIPAL, holder.instance))["offers"]
    assert len(offers) == slots
    async with sqlite_db() as db:
        pm = await db.get(Item, ("office_pm", "second"))
        assert bool(pm.body.get("executor_instance")) == (slots == 2)
    first = offers[0]
    if slots == 1:
        async with sqlite_db() as db:
            row = await db.get(Offer, first["offer_id"])
            row.expires_at = utc_naive_now() - timedelta(seconds=1)
            await db.commit()
        await _step(sqlite_db, "second")
        first, = (await probing.office_wait(PRINCIPAL, holder.instance))["offers"]
    await accept.office_accept(PRINCIPAL, holder.instance, first["offer_id"], first["offer_epoch"])
    await _step(sqlite_db, "third")
    async with sqlite_db() as db:
        pm = await db.get(Item, ("office_pm", "third"))
        assert pm.body["stage"] == pm_owner_choice.CHOOSING
        assert not pm.body.get("executor_instance")
