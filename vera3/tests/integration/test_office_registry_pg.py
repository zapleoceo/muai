"""Реестр исполнителей Офиса v2 (миграция 075) на живом Postgres.

075 накатывается дважды и совместима с контрактной DDL; два одновременных ответа на одну
пробу засчитываются один раз (строки под FOR UPDATE); тень с реестром пишет только
office_dispatch_shadow — ни office_task_dispatch, ни аренд.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
MIGRATION = INFRA / "migrations" / "075_office_executor_registry.sql"
CONTRACT = INFRA / "sql" / "office_v2_e0_contract.sql"
TABLES = ("office_probes", "office_executor_events", "office_executors")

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


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_075_is_idempotent_and_matches_the_contract():
    schema = f"registry_075_{uuid4().hex}"
    # Closing this uncommitted connection rolls back the entire test schema.
    async with create_async_engine(TEST_DB_URL, poolclass=NullPool).connect() as conn:
        await conn.execute(sa_text(f"CREATE SCHEMA {schema}"))
        await conn.execute(sa_text(f"SET LOCAL search_path TO {schema}"))
        await conn.execute(sa_text("CREATE TABLE room_lease_instances (instance_id varchar(64) PRIMARY KEY)"))
        await conn.execute(sa_text(
            "CREATE TABLE schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        created = set((await conn.execute(sa_text(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = current_schema()"))).scalars())
        assert created == {*TABLES, "room_lease_instances", "schema_migrations"}
        for stmt in _statements(CONTRACT):
            if any(f"EXISTS {t} " in stmt or f"ON {t} " in stmt for t in TABLES):
                await conn.execute(sa_text(stmt))
        columns = set((await conn.execute(sa_text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'office_executors'"))).scalars())
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations "
            "WHERE version = '075_office_executor_registry'"))).scalar_one()
    assert {"executor_id", "status", "ready_until", "tier", "epoch"} <= columns
    assert applied == 1


async def test_two_concurrent_answers_count_the_probe_once(pg_db):
    from vera_shared.db.models_office_registry import OfficeExecutorEventRow as E
    from vera_shared.office.registry import enrollment, probing
    from vera_shared.room.lease_instances import register_instance

    issued = await register_instance(principal="claude")
    handle = issued["instance"]
    await enrollment.office_hello("claude", handle, enrollment.HelloClaim(
        "claude-code", "acer", None, ("Vera",)))
    probe = (await probing.office_wait("claude", handle))["probes"][0]
    replies = await asyncio.gather(*(probing.office_probe_result(
        "claude", handle, probe["probe_id"], probe["challenge"]) for _ in range(3)))
    verdicts = [r.verdict for r in replies]
    assert all(v.passed and v.status == "ready" for v in verdicts)
    assert len({v.ready_until for v in verdicts}) == 1
    async with pg_db() as s:
        passed = (await s.execute(select(func.count()).where(
            E.kind == "probe_passed"))).scalar_one()
    assert passed == 1


async def test_shadow_with_the_registry_writes_only_the_shadow_table(pg_db):
    from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow as Shadow
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow as Dispatch
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import shadow
    from vera_shared.office.dispatch.wiring import shadow_router
    from vera_shared.office.registry import enrollment, probing
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.timeutil import utc_naive_now

    issued = await register_instance(principal="claude")
    await enrollment.office_hello("claude", issued["instance"], enrollment.HelloClaim(
        "claude-code", "acer", None, ("Vera",)))
    probe = (await probing.office_wait("claude", issued["instance"]))["probes"][0]
    await probing.office_probe_result("claude", issued["instance"], probe["probe_id"],
                                      probe["challenge"])
    await set_project_grants(room="main", project="Vera", principals=["claude"],
                             changed_by="dima", reason="тень")
    async with pg_db() as s:
        s.add(RoomTaskRow(room="main", task_id="t", created_by="dot", status="open",
                          fencing_token=0, paths=[], project="Vera",
                          created_at=utc_naive_now() - timedelta(seconds=1)))
        await s.commit()
    assert await shadow.shadow_pass(shadow_router()) == 1
    async with pg_db() as s:
        row = (await s.execute(select(Shadow.reason, Shadow.policy_version))).one()
        dispatch_rows = (await s.execute(select(func.count()).select_from(Dispatch))).scalar_one()
        leased = (await s.execute(select(func.count()).select_from(RoomTaskRow).where(
            RoomTaskRow.lease_holder.is_not(None)))).scalar_one()
    assert tuple(row) == ("no_rule", 1)
    assert (dispatch_rows, leased) == (0, 0)


async def test_two_sessions_one_account_epoch_and_project_proof(pg_db, monkeypatch):
    """Читаем текущий реестр и проверяем решение маршрутизатора без выдачи задач."""
    from datetime import UTC, datetime

    base = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(base / "tests"))
    monkeypatch.syspath_prepend(str(base / "services/dashboard/src"))
    monkeypatch.setenv("OFFICE_ROOM", "main")
    from dashboard.console.registrations import registrations
    from office_access_kit import answer, grant, workspace
    from vera_shared.office.dispatch.wiring import shadow_router
    from vera_shared.office.ports.router import RouteContext
    from vera_shared.office.registry import enrollment, probing
    from vera_shared.office.registry.access_contract import AttestationRejected
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.access_workspaces_service import revoke_workspace
    from vera_shared.office.registry.directory import PgExecutorDirectory
    from vera_shared.office.registry.pg_project_access import PgProjectAccess
    from vera_shared.office.routing.rules_service import set_routing_rule
    from vera_shared.room.lease_check import StaleInstance
    from vera_shared.room.lease_instances import register_instance

    def now():
        return datetime.now(UTC)

    async def registry(at=None):
        async with pg_db() as s:
            return {r.raw_label: r for r in await registrations(s, (at or now()).replace(tzinfo=None))}

    async def ready(handle):
        probe = (await probing.office_wait("claude", handle))["probes"][0]
        result = await probing.office_probe_result("claude", handle, probe["probe_id"], probe["challenge"])
        assert result.current_status == "ready"
        return probe

    ctx = RouteContext("main", "synthetic", "Vera", "default", 1)
    directory = PgExecutorDirectory(access=PgProjectAccess("main"))
    router = shadow_router(directory=directory)
    probes = PgAccessProbes("main")

    async def prove(handle):
        probe = await probes.issue("claude", handle, "ws-acer", "Vera", now())
        await probes.answer("claude", handle, answer(probe), now())

    await grant()
    await workspace()
    await set_routing_rule(task_type="default", candidates=["primary"], changed_by="test", reason="A/B")
    claim = enrollment.HelloClaim("fixture", "acer", "claude", ("Vera",), registration_version=2)
    a, b = [await register_instance(principal="claude", label=name) for name in ("A", "B")]
    for issued in (a, b):
        state = await enrollment.office_hello("claude", issued["instance"], claim)
        assert state["status"] == "enrolling" and state["account_checked"]
    rows = await registry()
    assert set(rows) == {"A", "B"} and len({r.reference for r in rows.values()}) == 2
    assert all(r.account == "claude" and not r.verified_projects for r in rows.values())
    assert (await router.decide(ctx, now())).executor_ids == ()
    old = a["instance"]
    first = await ready(old)
    await ready(b["instance"])
    assert (await router.decide(ctx, now())).executor_ids == ()
    await prove(old)
    pending = await probes.issue("claude", old, "ws-acer", "Vera", now())
    rows = await registry()
    assert rows["A"].verified_projects == ["vera"] and rows["B"].verified_projects == []
    assert all(not snap.projects_available for snap in await PgExecutorDirectory().snapshots(now()))
    assert (await router.decide(ctx, now())).executor_ids == (a["instance_id"],)

    resumed = await register_instance(principal="claude", resume=old)
    handle = resumed["instance"]
    assert (await registry())["A"].status == "reconnect"
    assert (await router.decide(ctx, now())).executor_ids == ()
    with pytest.raises(StaleInstance):
        await probing.office_wait("claude", old)
    await enrollment.office_hello("claude", handle, claim)
    late = await probing.office_probe_result("claude", handle, first["probe_id"], first["challenge"])
    assert not late.verdict.passed and late.current_status == "enrolling"
    with pytest.raises(AttestationRejected):
        await probes.answer("claude", handle, answer(pending), now())
    assert not (await registry())["A"].verified_projects
    await ready(handle)
    assert (await router.decide(ctx, now())).executor_ids == ()
    await prove(handle)
    assert (await router.decide(ctx, now())).executor_ids == (a["instance_id"],)
    future = now() + timedelta(seconds=enrollment.READY_TTL_S + 1)
    assert (await router.decide(ctx, future)).executor_ids == ()
    assert (await registry(future))["A"].status == "expired"
    await revoke_workspace("ws-acer", by="test", reason="A/B")
    assert (await router.decide(ctx, now())).executor_ids == ()
    after = await registry()
    assert after["B"] == rows["B"]
    assert not after["A"].verified_projects and after["A"].status == "ready"
