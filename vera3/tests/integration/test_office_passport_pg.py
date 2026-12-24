"""Миграция 093 (паспорт v3) на живом Postgres: идемпотентна и поверх 075."""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"
REGISTRY = MIGRATIONS / "075_office_executor_registry.sql"
PASSPORT = MIGRATIONS / "093_office_executor_reports.sql"
BROKER_ACCOUNT = MIGRATIONS / "121_office_executor_broker_account.sql"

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


async def test_migration_093_is_idempotent_on_top_of_075():
    schema = f"passport_093_{uuid4().hex}"
    async with create_async_engine(TEST_DB_URL, poolclass=NullPool).connect() as conn:
        await conn.execute(sa_text(f"CREATE SCHEMA {schema}"))
        await conn.execute(sa_text(f"SET LOCAL search_path TO {schema}"))
        await conn.execute(sa_text("CREATE TABLE room_lease_instances (instance_id varchar(64) PRIMARY KEY)"))
        await conn.execute(sa_text(
            "CREATE TABLE schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for stmt in _statements(REGISTRY):
            await conn.execute(sa_text(stmt))
        for _ in range(2):
            for stmt in _statements(PASSPORT):
                await conn.execute(sa_text(stmt))
        columns = set((await conn.execute(sa_text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'office_executors'"))).scalars())
        reports = set((await conn.execute(sa_text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'office_executor_reports'"))).scalars())
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations "
            "WHERE version = '093_office_executor_reports'"))).scalar_one()
    assert {"plan", "account_label", "account_provider", "model", "hardware", "limits",
            "limits_source", "limits_measured_at", "work"} <= columns
    assert reports == {"id", "executor_id", "at", "body"}
    assert applied == 1


async def test_migration_121_adds_broker_account_idempotently():
    schema = f"broker_account_121_{uuid4().hex}"
    async with create_async_engine(TEST_DB_URL, poolclass=NullPool).connect() as conn:
        await conn.execute(sa_text(f"CREATE SCHEMA {schema}"))
        await conn.execute(sa_text(f"SET LOCAL search_path TO {schema}"))
        await conn.execute(sa_text("CREATE TABLE room_lease_instances (instance_id varchar(64) PRIMARY KEY)"))
        await conn.execute(sa_text(
            "CREATE TABLE schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for stmt in _statements(REGISTRY) + _statements(PASSPORT):
            await conn.execute(sa_text(stmt))
        for _ in range(2):
            for stmt in _statements(BROKER_ACCOUNT):
                await conn.execute(sa_text(stmt))
        column = (await conn.execute(sa_text(
            "SELECT data_type, character_maximum_length, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'office_executors' "
            "AND column_name = 'broker_account'"))).one()
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations "
            "WHERE version = '121_office_executor_broker_account'"))).scalar_one()
    assert tuple(column) == ("character varying", 64, "YES")
    assert applied == 1
