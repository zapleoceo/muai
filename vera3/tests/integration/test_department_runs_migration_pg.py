"""PostgreSQL: migration 127 moves department documents into rows, the store reads them back unchanged,
and the rollback returns everything the previous code needs."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from dashboard.console.department import store
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.db.models_department import DepartmentRunRow

pytestmark = pytest.mark.asyncio
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
UP, DOWN = "127_department_runs.sql", "rollback/127_department_runs.down.sql"
TABLES = ("department_runs", "department_steps", "department_calls", "department_memory", "department_prefetch",
          "department_cursors")
AT, CREATED = "2026-12-20T03:00:05+00:00", "2026-12-20T03:00:00.123456+00:00"
EVENT = {
    "id": "e1", "source": "schedule", "kind": "daily", "external_id": "d1:x", "created": CREATED, "at": AT,
    "state": "done", "priority": "batch", "digest": "d", "data": {"payload": {"scheduled_at": "x"}},
    "agent": "staff-iris", "duty": "d1", "duty_rev": 1, "version": 2, "policy_rev": 1, "grant_rev": 1,
    "prompt": "Отчёт", "answer": "Готово", "jobs": [71, 72], "actions": [{"tool": "office.queue", "args": {}, "status": "done"}],
    "trace": [{"at": AT, "stage": "event", "message": "schedule · daily"},
              {"at": AT, "stage": "agent", "message": "Запрос №71"}]}
UNMATCHED = {"id": "e2", "source": "office", "kind": "blocked", "external_id": "7", "created": CREATED, "at": AT,
             "state": "unmatched", "priority": "batch", "digest": "d2", "data": {"payload": {}}, "jobs": [],
             "actions": [], "trace": [{"at": AT, "stage": "event", "message": "office · blocked"}]}
OTHER = {
    ("attempt", "t71"): {"id": "t71", "at": AT, "job_id": 71},
    ("dep_memory", "m1"): {"id": "m1", "at": AT, "answer": "Итог"},
    ("dep_prefetch", "p1"): {"id": "p1", "at": AT, "digest": "f", "event": "e1"},
    ("dep_cursor", "vera:gmail"): {"id": "vera:gmail", "last": 5, "high": 9, "after": [AT, 7]},
    ("dep_cursor", "office:done"): {"id": "office:done", "last": 5},
    ("dep_grant", "staff-iris"): {"id": "staff-iris", "rev": 1}}


@pytest_asyncio.fixture
async def db(monkeypatch) -> AsyncIterator[tuple[asyncpg.Connection, str]]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    schema = f"dep127_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(st, "get_session", session)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text)")
        await conn.execute("INSERT INTO schema_migrations VALUES ('127_department_runs')")
        await conn.execute(_sql("084_console_studio_items.sql", schema))
        yield conn, schema
    finally:
        await engine.dispose()
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP SCHEMA IF EXISTS {schema}_rb CASCADE")
        await conn.close()


def _sql(name: str, schema: str) -> str:
    text = "\n".join(line for line in (MIGRATIONS / name).read_text(encoding="utf8").splitlines()
                     if not line.startswith("\\"))
    return text.replace("rollback_127", f"{schema}_rb").replace("public.", f"{schema}.")


async def _put(conn, kind: str, body: dict) -> None:
    await conn.execute("INSERT INTO console_studio_items VALUES ($1, $2, $3::jsonb)", kind, body["id"], json.dumps(body))


async def _documents(conn) -> dict[tuple[str, str], dict]:
    return {(r["kind"], r["id"]): json.loads(r["body"])
            for r in await conn.fetch("SELECT kind, id, body FROM console_studio_items")}


async def _fill(conn) -> None:
    for body in (EVENT, UNMATCHED):
        await _put(conn, "dep_event", body)
    for (kind, _), body in OTHER.items():
        await _put(conn, kind, body)


async def test_127_copies_the_documents_and_the_store_reads_them(db):
    conn, schema = db
    await _fill(conn)
    before = await _documents(conn)
    await conn.execute(_sql(UP, schema))
    await conn.execute(_sql(UP, schema))
    assert await _documents(conn) == before
    assert await store.require("e1") == {**EVENT, "rank": 2, "started_at": AT}
    assert await store.require("e2") == {**UNMATCHED, "rank": 2, "agent": None, "duty": None}
    calls = await conn.fetch("SELECT n, ticket, state, job_id FROM department_calls ORDER BY n")
    assert [tuple(c) for c in calls] == [(0, "t71", "done", 71), (1, "before-127:e1:1", "done", 72)]
    assert await store.memory("m1") == "Итог"
    assert await store.prefetched("p1") == ("f", "e1")
    assert await store.cursors() == {"vera:gmail": {"last": 5, "high": 9, "after": [AT, 7]}, "office:done": {"last": 5}}
    assert (await st.scheduled_duty_runs(["d1"])) == {"d1": {"id": "e1", "state": "done", "started_at": AT}}


async def test_127_columns_match_the_models(db):
    conn, schema = db
    await conn.execute(_sql(UP, schema))
    for name in TABLES:
        table = DepartmentRunRow.metadata.tables[name]
        found = await conn.fetch("SELECT column_name, is_nullable = 'YES' AS free FROM information_schema.columns"
                                 " WHERE table_schema = $1 AND table_name = $2", schema, name)
        assert {r["column_name"]: r["free"] for r in found} == {c.name: c.nullable for c in table.columns}


async def test_127_waits_for_unfinished_events(db):
    conn, schema = db
    await _put(conn, "dep_event", {**EVENT, "state": "running"})
    with pytest.raises(asyncpg.RaiseError, match="незавершённые"):
        await conn.execute(_sql(UP, schema))
    await conn.execute("ROLLBACK")
    assert await conn.fetchval("SELECT to_regclass('department_runs')") is None


MOVED = ("dep_event", "dep_memory", "dep_prefetch", "dep_cursor")


async def _waiting(conn, schema: str, count: int = 1) -> None:
    """Until `count` connections are blocked on the old table."""
    for _ in range(80):
        if await conn.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = to_regclass($1)",
                               f"{schema}.console_studio_items") >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("nobody waits for the lock")


async def _late(kind: str) -> None:
    await st.put(kind, "late", {**EVENT, "last": 1})


async def _late_atomic(kind: str) -> None:
    async with st.atomic():
        await _late(kind)


async def test_127_refuses_a_writer_that_waited_for_the_move(db):
    conn, schema = db
    await _fill(conn)
    head, end = _sql(UP, schema).rsplit("COMMIT;", 1)
    await conn.execute(head)
    writers = [asyncio.create_task(_late(kind)) for kind in (*MOVED, "plan", "inbox_job", "office_pm")]
    await _waiting(conn, schema, len(writers))
    await conn.execute("COMMIT;" + end)
    results = await asyncio.gather(*writers, return_exceptions=True)
    assert all("127" in str(r) for r in results[:4]) and results[4:] == [None, None, None]
    assert await conn.fetchval("SELECT count(*) FROM console_studio_items WHERE id = 'late'") == 3
    with pytest.raises(DBAPIError, match="127"):
        await _late_atomic("dep_event")
    with pytest.raises(asyncpg.RaiseError, match="127"):
        await conn.execute("UPDATE console_studio_items SET body = body WHERE kind = 'dep_cursor'")
    await st.put("dep_grant", "staff-iris", {"rev": 2})
    await conn.execute(_sql(DOWN, schema))
    for kind in MOVED:
        await _late_atomic(kind)


async def test_127_takes_the_studio_lock_first(db):
    conn, schema = db
    await _fill(conn)
    other = await asyncpg.connect(os.environ["TEST_DATABASE_URL"].replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await other.execute(f"SET search_path TO {schema}")
        await other.execute("BEGIN")
        await other.execute("SELECT pg_advisory_xact_lock($1)", repo.LOCK_KEY)
        move = asyncio.create_task(conn.execute(_sql(UP, schema)))
        await asyncio.sleep(0.5)
        assert not move.done()
        await _put(other, "dep_event", {**UNMATCHED, "id": "e3"})
        await other.execute("COMMIT")
        await move
    finally:
        await other.close()
    assert (await store.require("e3"))["state"] == "unmatched"  # written before the border, so moved


async def test_127_sees_an_unfinished_event_of_the_writer_it_waited_for(db):
    conn, schema = db
    other = await asyncpg.connect(os.environ["TEST_DATABASE_URL"].replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await other.execute(f"SET search_path TO {schema}")
        await other.execute("BEGIN")
        await _put(other, "dep_event", {**EVENT, "state": "queued"})
        move = asyncio.create_task(conn.execute(_sql(UP, schema)))
        await _waiting(other, schema)
        await other.execute("COMMIT")
        with pytest.raises(asyncpg.RaiseError, match="незавершённые"):
            await move
    finally:
        await other.close()
    await conn.execute("ROLLBACK")
    assert await conn.fetchval("SELECT to_regclass('department_runs')") is None


async def test_127_rollback_returns_the_documents(db):
    conn, schema = db
    await _fill(conn)
    before = await _documents(conn)
    await conn.execute(_sql(UP, schema))
    await store.save_cursor("office:done", {"last": 8})
    row = await store.require("e2")
    step = {"at": AT, "stage": "control", "message": "Стоп"}
    await store.save({**row, "state": "cancelled", "trace": [*row["trace"], step]})
    await store.save({**row, "id": "r1", "role": "pm"})
    await conn.execute(_sql(DOWN, schema))
    after = await _documents(conn)
    assert after.pop(("dep_cursor", "office:done")) == {"id": "office:done", "last": 8}
    before.pop(("dep_cursor", "office:done"))
    before["dep_event", "e1"]["started_at"] = AT
    before["dep_event", "e2"] |= {"state": "cancelled", "trace": [*UNMATCHED["trace"], step], "duty": None}
    assert after == before
    assert await conn.fetchval("SELECT to_regclass('department_runs')") is None
    assert await conn.fetchval(f"SELECT count(*) FROM {schema}_rb.department_runs") == 3
    assert await conn.fetchval("SELECT count(*) FROM schema_migrations") == 0


async def test_127_rollback_drops_empty_tables(db):
    conn, schema = db
    await conn.execute(_sql(UP, schema))
    await conn.execute(_sql(DOWN, schema))
    assert await conn.fetchval("SELECT to_regclass('department_runs')") is None
    assert await conn.fetchval("SELECT to_regnamespace($1)", f"{schema}_rb") is None
