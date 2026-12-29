"""New Room orders enter the existing department queue on the next PM tick."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import pm_first_pass, pm_server_role
from dashboard.console.department import store
from test_pm_engine import broker as broker_fixture
from test_pm_first_pass import card
from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
broker = broker_fixture


async def test_pm_tick_admits_only_recent_orders_once(broker):
    now = utc_naive_now()
    async with get_session() as db:
        db.add_all([card("new"), card("old", created_at=now - timedelta(minutes=2)),
                    card("private", personal=True), card("manual", auto_pickup=False)])
    await pm_server_role.intake()
    await pm_server_role.intake()
    row, = await store.rows()
    assert row["data"]["payload"]["task_id"] == "new"
    assert await pm_first_pass.start(utc_naive_now()) == ["old"]


async def test_recent_scan_failure_does_not_skip_prepared_work(broker, monkeypatch):
    async with get_session() as db:
        db.add(card("ready"))
    assert await pm_first_pass.start(utc_naive_now()) == ["ready"]
    monkeypatch.setattr(pm_first_pass, "start", AsyncMock(side_effect=RuntimeError("offline")))
    await pm_server_role.intake()
    row, = await store.rows()
    assert row["data"]["payload"]["task_id"] == "ready"
