"""Политика маршрутизации Офиса v2 (миграция 074) на живом Postgres.

074 накатывается дважды поверх пустой схемы и совместима с контрактной DDL правил;
две одновременные записи допуска не делят одну версию; тень с SolRouter пишет только
office_dispatch_shadow — ни office_task_dispatch, ни аренд.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
MIGRATION = INFRA / "migrations" / "074_office_routing_policy.sql"
CONTRACT = INFRA / "sql" / "office_v2_e0_contract.sql"

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _statements(path: Path) -> list[str]:
    body = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))
    return [s.strip() for s in body.split(";")
            if s.strip() and s.strip().upper() not in ("BEGIN", "COMMIT")]


def _block(path: Path, table: str) -> str:
    return next(s for s in _statements(path) if f"TABLE IF NOT EXISTS {table} " in s)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_074_is_idempotent_and_matches_the_contract(pg_db):
    from vera_shared.db.engine import get_engine
    async with get_engine().begin() as conn:
        await conn.execute(sa_text("DROP TABLE office_project_grants, office_routing_rules"))
        await conn.execute(sa_text("ALTER TABLE office_dispatch_shadow DROP COLUMN policy_version"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        await conn.execute(sa_text(_block(CONTRACT, "office_routing_rules")))
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations "
            "WHERE version = '074_office_routing_policy'"))).scalar_one()
        assert (await conn.execute(sa_text(
            "SELECT count(*) FROM information_schema.columns WHERE table_name = "
            "'office_dispatch_shadow' AND column_name = 'policy_version' "
            "AND is_nullable = 'YES'"))).scalar_one() == 1
        await conn.execute(sa_text(
            "INSERT INTO office_project_grants (room, project, version, principals, "
            "changed_by, reason) VALUES ('main', 'vera', 1, '[\"claude\"]', 'dima', 'r')"))
        with pytest.raises(IntegrityError, match="ck_office_project_grants_principals"):
            async with conn.begin_nested():
                await conn.execute(sa_text(
                    "INSERT INTO office_project_grants (room, project, version, principals, "
                    "changed_by, reason) VALUES ('main', 'vera', 2, '{}', 'dima', 'r')"))
        for bad in ("Vera", "", " vera", "проект"):
            with pytest.raises(IntegrityError, match="ck_office_project_grants_key"):
                async with conn.begin_nested():
                    await conn.execute(sa_text(
                        "INSERT INTO office_project_grants (room, project, version, principals, "
                        "changed_by, reason) VALUES ('main', :p, 3, '[]', 'dima', 'r')"),
                        {"p": bad})
    assert applied == 1


async def test_concurrent_grant_writes_never_share_a_version(pg_db):
    from vera_shared.db.models_office_routing import OfficeProjectGrantRow as G
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.office.routing.policy_repo import GrantVersionConflict

    results = await asyncio.gather(*(set_project_grants(
        room="main", project="Vera", principals=[name], changed_by="dima", reason="гонка")
        for name in ("claude", "codex", "dot")), return_exceptions=True)
    versions = [r for r in results if isinstance(r, int)]
    assert all(isinstance(r, int | GrantVersionConflict) for r in results)
    async with pg_db() as s:
        stored = list((await s.execute(select(G.version).order_by(G.version))).scalars())
    assert sorted(versions) == stored
    assert len(set(stored)) == len(stored) >= 1


async def test_shadow_with_grant_policy_writes_only_the_shadow_table(pg_db):
    from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow as Shadow
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow as Dispatch
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import shadow
    from vera_shared.office.dispatch.wiring import shadow_router
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    async with pg_db() as s:
        for task_id, project in (("granted", "Vera"), ("ungranted", "SIM"), ("bare", None)):
            s.add(RoomTaskRow(room="main", task_id=task_id, created_by="dot", status="open",
                              fencing_token=0, paths=[], project=project,
                              created_at=now - timedelta(seconds=1)))
        await s.commit()
    await set_project_grants(room="main", project="Vera", principals=["claude"],
                             changed_by="dima", reason="тень")
    assert await shadow.shadow_pass(shadow_router()) == 3
    async with pg_db() as s:
        reasons = {t: (r, v) for t, r, v in (await s.execute(
            select(Shadow.task_id, Shadow.reason, Shadow.policy_version))).all()}
        dispatch_rows = (await s.execute(select(func.count()).select_from(Dispatch))).scalar_one()
        leased = (await s.execute(select(func.count()).select_from(RoomTaskRow).where(
            RoomTaskRow.lease_holder.is_not(None)))).scalar_one()
    assert reasons == {"granted": ("none_authorized", 1), "ungranted": ("none_authorized", None),
                       "bare": ("unknown_project", None)}
    assert (dispatch_rows, leased) == (0, 0)
