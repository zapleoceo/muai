"""Две выборки тени на живом Postgres: основная (registry) пишется как прежде, включая
help-*; вторая (presence) — те же ключи раундов и decided_at, с config, без help-*;
офера нет."""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary,dot:primary")
    monkeypatch.setenv("OFFICE_SHADOW_PRESENCE", "on")
    monkeypatch.delenv("OFFICE_DISPATCH_CANARY", raising=False)
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_shadow_pass_records_present_candidates_and_skips_help(pg_db):
    from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow as R
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
    from vera_shared.db.models_office_shadow_presence import (
        OfficeDispatchShadowPresenceRow as P,
    )
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
    from vera_shared.office.dispatch import live, wiring
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.timeutil import utc_naive_now

    await set_project_grants(room="main", project="office", principals=["claude", "dot"],
                             changed_by="test", reason="тень")
    now = utc_naive_now()
    async with pg_db() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   changed_by="test", reason="тень"))
        s.add(RoomMessageRow(room="main", message_id="m1", from_agent="claude", body="x",
                             created_at=now - timedelta(minutes=2)))
        for task_id in ("office-1", "help-vc-1"):
            s.add(RoomTaskRow(room="main", task_id=task_id, created_by="vera", status="open",
                              fencing_token=0, paths=[], project="Office",
                              created_at=now - timedelta(seconds=1)))
        await s.commit()

    from vera_shared.office.dispatch.shadow import shadow_pass

    sample = wiring.presence_sample(datetime(2026, 12, 14, 9, 30, tzinfo=UTC))
    assert sample is not None
    assert await shadow_pass(wiring.shadow_router(), presence=sample) >= 1
    assert await live.live_pass(wiring.shadow_router()) == 0
    async with pg_db() as s:
        registry = (await s.execute(select(R.task_id, R.offer_epoch, R.round, R.decided_at,
                                           R.reason, R.executor_ids))).all()
        presence = (await s.execute(select(P.task_id, P.offer_epoch, P.round, P.decided_at,
                                           P.reason, P.executor_ids, P.config,
                                           P.measured_at))).all()
        offers = (await s.execute(select(func.count()).select_from(OfficeOfferRow))).scalar_one()
    assert {r.task_id for r in registry} == {"office-1", "help-vc-1"}
    assert {r.task_id for r in presence} == {"office-1"}
    office = {(r.offer_epoch, r.round, r.decided_at) for r in registry if r.task_id == "office-1"}
    assert office == {(r.offer_epoch, r.round, r.decided_at) for r in presence}
    assert all(r.reason != "ranked" and r.executor_ids == [] for r in registry)
    assert all(r.measured_at is not None and r.measured_at >= r.decided_at for r in presence)
    assert all(r.reason == "ranked" and r.executor_ids == ["presence:claude"]
               and r.config == ("presence window=15m tiers=claude:primary,dot:primary "
                                "on_since=2026-12-14T09:30:00Z")
               for r in presence)
    assert offers == 0
