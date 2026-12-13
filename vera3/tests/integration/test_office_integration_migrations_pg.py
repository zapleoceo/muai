"""Миграции 074–079 интеграционного дерева Офиса v2 на живом Postgres, в отдельной схеме.

С нуля поверх минимальных таблиц, какими они были до 074; повторный накат ничего не меняет;
колонки office_offers и office_access_* совпадают с ORM; CHECK видов событий после 076 и 079
принимает каждый вид из EVENT_KINDS. Только синтетика.
"""
from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"
VERSIONS = ("074_office_routing_policy", "075_office_executor_registry", "076_office_offers",
            "077_office_workspace_access", "078_console_secrets", "079_room_event_source_kind")
PREREQUISITES = ("schema_migrations", "room_lease_instances", "room_tasks", "room_task_events",
                 "room_oauth_grants", "office_dispatch_shadow")
CREATED = ("office_project_grants", "office_routing_rules", "office_executors",
           "office_executor_events", "office_probes", "office_offers",
           "office_access_workspaces", "office_access_probes", "office_access_results",
           "console_secrets")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

_SNAPSHOT = """
SELECT 'index ' || tablename || ' ' || indexname || ' ' || indexdef
  FROM pg_indexes WHERE schemaname = current_schema()
UNION ALL
SELECT 'constraint ' || conrelid::regclass::text || ' ' || conname || ' '
       || pg_get_constraintdef(oid) || ' validated=' || convalidated::text
  FROM pg_constraint
 WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
UNION ALL
SELECT 'column ' || table_name || '.' || column_name || ' ' || data_type || ' '
       || is_nullable || ' ' || coalesce(column_default, '')
  FROM information_schema.columns WHERE table_schema = current_schema()
"""


def _statements(path: Path) -> list[str]:
    body = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))
    # 079 carries a DO $$ … $$ block: its inner semicolons do not end a statement.
    statements: list[str] = []
    buf = ""
    for i, part in enumerate(body.split("$$")):
        if i % 2:
            buf += f"$${part}$$"
            continue
        head, *rest = part.split(";")
        buf += head
        for piece in rest:
            statements.append(buf)
            buf = piece
    statements.append(buf)
    return [s.strip() for s in statements
            if s.strip() and s.strip().upper() not in ("BEGIN", "COMMIT")]


def _pre_076_kinds() -> str:
    from vera_shared.db.models_room import EVENT_KINDS

    return ", ".join(f"'{k}'" for k in EVENT_KINDS if not k.startswith("offer_"))


async def _create_prerequisites(conn: AsyncConnection) -> None:
    # Minimal shape of the tables 074–079 touch, as they stood before 074 (no source_kind,
    # kind CHECK without offer_*): only the columns and keys the migrations reference.
    for ddl in (
        "CREATE TABLE schema_migrations (version text PRIMARY KEY, note text, "
        "applied_at timestamp DEFAULT now())",
        "CREATE TABLE room_lease_instances (instance_id varchar(64) PRIMARY KEY)",
        "CREATE TABLE room_tasks (room varchar(64), task_id varchar(128), "
        "PRIMARY KEY (room, task_id))",
        "CREATE TABLE room_task_events (id bigserial PRIMARY KEY, room varchar(64) NOT NULL, "
        "task_id varchar(128) NOT NULL, kind varchar(32) NOT NULL, "
        f"CONSTRAINT ck_room_task_events_kind CHECK (kind IN ({_pre_076_kinds()})))",
        "CREATE TABLE room_oauth_grants (token_hash varchar(64) PRIMARY KEY)",
        "CREATE TABLE office_dispatch_shadow (id bigserial PRIMARY KEY)",
    ):
        await conn.execute(sa_text(ddl))


async def _apply(conn: AsyncConnection) -> None:
    for version in VERSIONS:
        for stmt in _statements(MIGRATIONS / f"{version}.sql"):
            await conn.execute(sa_text(stmt))


async def _rows(conn: AsyncConnection, sql: str) -> list[tuple]:
    return [tuple(r) for r in (await conn.execute(sa_text(sql))).all()]


@asynccontextmanager
async def _isolated_schema(times: int = 1) -> AsyncIterator[AsyncConnection]:
    schema = f"integ_074_079_{uuid4().hex}"
    # Closing this uncommitted connection rolls back the entire test schema.
    async with create_async_engine(TEST_DB_URL, poolclass=NullPool).connect() as conn:
        await conn.execute(sa_text(f"CREATE SCHEMA {schema}"))
        await conn.execute(sa_text(f"SET LOCAL search_path TO {schema}"))
        await _create_prerequisites(conn)
        for _ in range(times):
            await _apply(conn)
        yield conn


async def test_migrations_074_to_079_apply_from_scratch():
    async with _isolated_schema() as conn:
        tables = {r[0] for r in await _rows(conn, "SELECT tablename FROM pg_tables "
                                                  "WHERE schemaname = current_schema()")}
        indexes = dict(await _rows(conn, "SELECT indexname, indexdef FROM pg_indexes "
                                         "WHERE schemaname = current_schema()"))
        constraints = await _rows(conn, """
            SELECT conrelid::regclass::text, contype::text, conname, pg_get_constraintdef(oid),
                   convalidated
              FROM pg_constraint
             WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())""")
        applied = {r[0] for r in await _rows(conn, "SELECT version FROM schema_migrations")}
    assert tables == {*PREREQUISITES, *CREATED}
    accepted = indexes["uq_office_offers_accepted"]
    assert "UNIQUE INDEX" in accepted and "(room, task_id, offer_epoch)" in accepted
    assert "WHERE" in accepted and "'accepted'" in accepted
    assert {"ix_office_offers_open", "ix_office_offers_task", "ix_office_access_probes_expiry",
            "ix_office_access_results_workspace", "pk_office_access_results",
            "ix_office_executors_ready", "office_routing_rules_task_type_version_key"} <= set(indexes)
    assert "(room, instance_id, project_key)" in indexes["pk_office_access_results"]
    fks = {(t, d) for t, kind, _, d, _ in constraints if kind == "f"}
    assert {t for t, _ in fks} == {"office_executors", "office_executor_events", "office_probes",
                                   "office_offers"}
    assert ("office_offers", "FOREIGN KEY (room, task_id) REFERENCES room_tasks(room, task_id)") in fks
    assert ("office_offers", "FOREIGN KEY (executor_id) "
                             "REFERENCES office_executors(executor_id)") in fks
    offer_checks = " ".join(d for t, kind, _, d, _ in constraints
                            if t == "office_offers" and kind == "c")
    assert "round >= 1" in offer_checks and "'withdrawn'" in offer_checks
    assert "accepted_fencing IS NOT NULL" in offer_checks
    validated = {name: ok for _, kind, name, _, ok in constraints if kind == "c"}
    assert validated["ck_room_task_events_kind"] is True
    assert validated["ck_room_task_events_source_kind"] is True
    assert validated["ck_room_oauth_grants_source_kind"] is True
    assert applied == set(VERSIONS) - {"078_console_secrets"}


async def test_reapplying_migrations_074_to_079_changes_nothing():
    async with _isolated_schema() as conn:
        before = sorted(await _rows(conn, _SNAPSHOT))
        await _apply(conn)
        after = sorted(await _rows(conn, _SNAPSHOT))
        counts = await _rows(conn, "SELECT version, count(*) FROM schema_migrations GROUP BY 1")
    assert after == before
    assert all(n == 1 for _, n in counts)


async def test_offer_and_access_tables_match_the_orm():
    from vera_shared.db.models_office_access import (
        OfficeAccessProbeRow,
        OfficeAccessResultRow,
        OfficeAccessWorkspaceRow,
    )
    from vera_shared.db.models_office_offers import OfficeOfferRow

    models = (OfficeOfferRow, OfficeAccessWorkspaceRow, OfficeAccessProbeRow,
              OfficeAccessResultRow)
    async with _isolated_schema() as conn:
        rows = await _rows(conn, "SELECT table_name, column_name, is_nullable "
                                 "FROM information_schema.columns "
                                 "WHERE table_schema = current_schema()")
    for model in models:
        table = model.__table__
        migrated = {c: n == "YES" for t, c, n in rows if t == table.name}
        assert migrated == {c.name: bool(c.nullable) for c in table.columns}, table.name


async def test_task_event_kind_check_accepts_every_event_kind():
    from vera_shared.db.models_room import EVENT_KINDS

    sources = ("human", "agent", "service", "test", None)
    insert = sa_text("INSERT INTO room_task_events (room, task_id, kind, source_kind) "
                     "VALUES ('main', 'synthetic', :kind, :source)")
    async with _isolated_schema() as conn:
        for i, kind in enumerate(EVENT_KINDS):
            await conn.execute(insert, {"kind": kind, "source": sources[i % len(sources)]})
        stored = {r[0] for r in await _rows(conn, "SELECT kind FROM room_task_events")}
        for kind, source in (("bogus", "agent"), ("offer_sent", "robot")):
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await conn.execute(insert, {"kind": kind, "source": source})
    assert stored == set(EVENT_KINDS)
