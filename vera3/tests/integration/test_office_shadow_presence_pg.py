"""Тень на каталоге присутствия на живом Postgres: раунд пишется с кандидатами
presence:*, голосовая просьба help-* не получает решения, офер не появляется."""
from __future__ import annotations

import os
from datetime import timedelta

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
    monkeypatch.delenv("OFFICE_SHADOW_DIRECTORY", raising=False)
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

    assert await shadow_pass(wiring.shadow_only_router()) >= 1
    assert await live.live_pass(wiring.shadow_router()) == 0
    async with pg_db() as s:
        rows = (await s.execute(select(R.task_id, R.reason, R.executor_ids))).all()
        offers = (await s.execute(select(func.count()).select_from(OfficeOfferRow))).scalar_one()
    assert {r.task_id for r in rows} == {"office-1"}
    assert all(r.reason == "ranked" and r.executor_ids == ["presence:claude"] for r in rows)
    assert offers == 0
