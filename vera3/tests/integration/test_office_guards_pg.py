"""Миграция 070 и сервис ограничителей на живом Postgres (изолированная схема).

070 идемпотентна, сидит каталог в observe, держит CHECK режима, уникальность версии и FK
срабатываний; set_guard_mode берёт FOR UPDATE и не теряет версию при гонке двух правок.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.office.policy import service, settings
from vera_shared.office.policy.action import GuardAction, GuardFacts
from vera_shared.office.policy.catalog import ACTION_GUARD_KEYS

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/070_office_guards.sql"
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


def _sql() -> str:
    return "\n".join(ln for ln in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))


@pytest_asyncio.fixture
async def db(monkeypatch):
    schema = "guards_" + uuid.uuid4().hex
    c = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await c.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(service, "get_session", session)
    monkeypatch.setattr(settings, "get_session", session)
    try:
        await c.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text, "
                        "applied_at timestamp DEFAULT now())")
        await c.execute(_sql())
        yield c
    finally:
        await engine.dispose()
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def test_migration_is_idempotent_and_seeds_catalog_in_observe(db):
    await db.execute(_sql())
    rows = await db.fetch("SELECT guard_key, mode, version FROM office_guards ORDER BY 1")
    # 070 сидит ограничители действий; task_janitor (позже) заводит ensure_guards при чтении
    assert [(r["guard_key"], r["mode"], r["version"]) for r in rows] == [
        (k, "observe", 1) for k in sorted(ACTION_GUARD_KEYS)]
    assert await db.fetchval("SELECT count(*) FROM office_guard_changes") == len(
        ACTION_GUARD_KEYS)
    assert await db.fetchval("SELECT count(*) FROM schema_migrations "
                             "WHERE version = '070_office_guards'") == 1


async def test_constraints_hold(db):
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("UPDATE office_guards SET mode = 'loud' WHERE guard_key = "
                         "'protected_branch'")
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute("INSERT INTO office_guard_changes (guard_key, version, mode, "
                         "changed_by, reason) VALUES ('protected_branch', 1, 'off', 'x', 'y')")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db.execute("INSERT INTO office_guard_hits (guard_key, mode, action, would_block) "
                         "VALUES ('auth', 'observe', 'deploy', true)")


async def test_check_and_settings_round_trip_on_postgres(db):
    decision = await service.check_action(GuardAction(
        kind="git_push", actor="codex", room="main", task_id="t1",
        facts=GuardFacts(branch="master", force=True)))
    assert decision.allowed and [h.guard_key for h in decision.hits] == ["protected_branch"]
    await settings.set_guard_mode("protected_branch", "off", expected_version=1,
                                  changed_by="owner", reason="неделя наблюдений")
    view = await settings.rollback_guard("protected_branch", 1, expected_version=2,
                                         changed_by="owner", reason="откат")
    assert (view["mode"], view["version"]) == ("observe", 3)
    [hit] = await settings.list_guard_hits("protected_branch")
    assert hit["data"]["facts"] == {"branch": "master", "force": True}


async def test_two_concurrent_edits_of_one_version_one_wins(db):
    async def edit(mode: str):  # observe/off: enforce без доверенного адаптера не включается
        return await settings.set_guard_mode("money_and_secrets", mode, expected_version=1,
                                             changed_by="owner", reason=mode)

    results = await asyncio.gather(edit("observe"), edit("off"), return_exceptions=True)
    assert sum(isinstance(r, settings.GuardVersionConflict) for r in results) == 1
    assert await db.fetchval("SELECT version FROM office_guards "
                             "WHERE guard_key = 'money_and_secrets'") == 2
