"""Пробы доступа к проекту (миграция 077) на живом Postgres.

077 накатывается дважды; три одновременных ответа на одну пробу принимаются ровно один
раз (строка пробы под FOR UPDATE); отзыв workspace ждёт commit транзакции, которая
держит блокировку политики разделяемой, как office_accept (#8917), и та транзакция видит
доступ, а следующая — уже нет."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import text as sa_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import answer, world  # noqa: E402

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATION = (Path(__file__).resolve().parents[2] / "infra" / "migrations"
             / "077_office_workspace_access.sql")
TABLES = ("office_access_results", "office_access_probes", "office_access_workspaces")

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
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_077_is_idempotent(pg_db):
    from vera_shared.db.engine import get_engine
    async with get_engine().begin() as conn:
        await conn.execute(sa_text(f"DROP TABLE {', '.join(TABLES)}"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        columns = set((await conn.execute(sa_text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'office_access_probes'"))).scalars())
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations "
            "WHERE version = '077_office_workspace_access'"))).scalar_one()
    assert {"nonce_sha256", "instance_id", "epoch", "grant_version", "used_at"} <= columns
    assert applied == 1


async def test_one_probe_answered_concurrently_is_accepted_once(pg_db):
    from vera_shared.db.models_office_access import OfficeAccessResultRow
    from vera_shared.office.registry.access_contract import AttestationRejected
    from vera_shared.office.registry.access_probes import PgAccessProbes

    _, handle, probe, now = await world()

    async def reply() -> str:
        try:
            await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
        except AttestationRejected as exc:
            return exc.reason
        return "ok"

    outcomes = await asyncio.gather(*(reply() for _ in range(3)))
    assert sorted(outcomes) == ["ok", "unknown_nonce", "unknown_nonce"]
    async with pg_db() as s:
        rows = (await s.execute(select(func.count()).select_from(
            OfficeAccessResultRow))).scalar_one()
    assert rows == 1


async def test_a_workspace_revoke_waits_for_a_shared_policy_hold(pg_db):
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.access_workspaces_service import revoke_workspace
    from vera_shared.office.registry.pg_project_access import PgProjectAccess
    from vera_shared.office.routing.policy_lock import hold_policy

    executor_id, handle, probe, now = await world()
    await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    access, epoch = PgProjectAccess("main"), probe.challenge.binding.epoch
    async with pg_db() as s:
        await hold_policy(s, exclusive=False)  # как office_accept до commit
        pending = asyncio.create_task(revoke_workspace("ws-acer", by="test", reason="отзыв"))
        await asyncio.sleep(0.5)
        assert not pending.done()
        assert await access.verified(executor_id, epoch, now, session=s) == {"vera"}
        await s.commit()
    assert await asyncio.wait_for(pending, 5) is True
    async with pg_db() as s:
        await hold_policy(s, exclusive=False)
        assert await access.verified(executor_id, epoch, datetime.now(UTC),
                                     session=s) == frozenset()
