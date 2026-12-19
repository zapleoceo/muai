"""Миграция 105 и тень D1 на живом Postgres: накат и откат, пишет только свою таблицу, реальный путь."""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import asyncpg
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
UP = INFRA / "migrations" / "105_dispatcher_shadow.sql"
DOWN = INFRA / "rollback" / "105_dispatcher_shadow_down.sql"
BROKER_KEY = "dispatcher-test-key"
VERDICT = '{"reaction": "reply_needed", "summary": "s", "reason": "r", "confidence": 0.5}'

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _sql(path: Path) -> str:
    # psql-команды (\set) asyncpg не понимает; остальное — тот же файл, что катится на прод.
    return "\n".join(ln for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.startswith("\\"))


@pytest_asyncio.fixture
async def pg_conn():
    conn = await asyncpg.connect(TEST_DB_URL.replace("postgresql+asyncpg:", "postgresql:"))
    yield conn
    await conn.close()


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset, pg_conn):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from server_dispatcher import (
        owner_rules,  # noqa: F401 — console_prefs и console_studio_items в схеме
    )
    from vera_shared.db import models_dispatcher, models_inbox  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    await pg_conn.execute(
        "DROP TABLE IF EXISTS dispatcher_shadow; DROP TABLE IF EXISTS dispatcher_shadow_105_saved;"
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now());"
        "DELETE FROM schema_migrations WHERE version = '105_dispatcher_shadow'")
    for _ in range(2):
        await pg_conn.execute(_sql(UP))
    yield get_session
    await close_engine()


async def _fingerprint(session) -> dict[str, str]:
    """md5 всех строк каждой таблицы схемы, кроме собственной таблицы тени."""
    names = (await session.execute(sa_text(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
        "AND tablename <> 'dispatcher_shadow' ORDER BY tablename"))).scalars().all()
    out = {}
    for name in names:
        out[name] = (await session.execute(sa_text(
            f'SELECT count(*)::text || md5(coalesce(string_agg(t::text, \'|\' ORDER BY t::text), \'\')) '
            f'FROM "{name}" t'))).scalar_one()
    return out


async def _shadow_row(conn: asyncpg.Connection, item_id: int, table: str = "dispatcher_shadow") -> None:
    await conn.execute(
        f"INSERT INTO {table} (item_id, source_kind, source_ref, received_at, decided_at,"
        " decision_ms, sla_state, reaction, decided_by)"
        " VALUES ($1, 'event', $2, now(), now(), 10, 'in_time', 'no_action', 'rule:x')",
        item_id, str(item_id))


async def test_migration_105_is_idempotent_and_checks_sla_state(pg_db):
    async with pg_db() as s:
        assert (await s.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'"
        ))).scalar_one() == 1
        with pytest.raises(IntegrityError, match="ck_dispatcher_shadow_sla"):
            await s.execute(sa_text(
                "INSERT INTO dispatcher_shadow (item_id, source_kind, source_ref, received_at,"
                " decided_at, decision_ms, sla_state, reaction, decided_by)"
                " VALUES (1, 'event', '1', now(), now(), 1, 'fast', 'spam', 'rule:x')"))


async def test_migration_105_up_down_up_keeps_rows(pg_db, pg_conn):
    await _shadow_row(pg_conn, 1)
    await pg_conn.execute(_sql(DOWN))
    assert await pg_conn.fetchval("SELECT to_regclass('public.dispatcher_shadow')") is None
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow_105_saved") == 1
    indexes = {r["indexname"] for r in await pg_conn.fetch(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'dispatcher_shadow_105_saved'")}
    assert indexes == {"dispatcher_shadow_105_saved_pkey", "ix_dispatcher_shadow_105_saved_decided"}
    assert await pg_conn.fetchval(
        "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'") == 0
    await pg_conn.execute(_sql(DOWN))  # повтор отката безопасен
    await pg_conn.execute(_sql(UP))  # повторный накат чистый: имена ключа и индекса свободны
    assert await pg_conn.fetchval(
        "SELECT count(*) FROM schema_migrations WHERE version = '105_dispatcher_shadow'") == 1
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow") == 0
    await _shadow_row(pg_conn, 1)
    await _shadow_row(pg_conn, 2)
    await pg_conn.execute(_sql(DOWN))  # второй откат дописывает остаток, первая запись не дублируется
    assert await pg_conn.fetchval("SELECT count(*) FROM dispatcher_shadow_105_saved") == 2
    assert await pg_conn.fetchval("SELECT to_regclass('public.dispatcher_shadow')") is None
    await pg_conn.execute(_sql(UP))


def _broker() -> httpx.MockTransport:
    """Брокер-подобный мок: без ключа проекта — 401 на любой запрос, включая опрос."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-Project-Key") != BROKER_KEY:
            return httpx.Response(401, json={"detail": "invalid project key"})
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": 7, "status": "pending"})
        return httpx.Response(200, json={"status": "done", "text": VERDICT, "route": {
            "queue": "agent.server-dispatcher", "version": 1, "steps": [{"model": "m"}]}})
    return httpx.MockTransport(handler)


def _search() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "X-Project-Key" not in request.headers
        return httpx.Response(200, json={"thread": [{"author": "A", "at": "t", "text": "привет"}],
                                         "degraded": False})
    return httpx.MockTransport(handler)


async def test_shadow_real_path_writes_only_its_own_table_pg(pg_db, monkeypatch):
    from server_dispatcher import service, shadow
    from server_dispatcher.queue_client import broker_http
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.timeutil import utc_naive_now

    for name, value in (("BROKER_URL", "http://broker"), ("DISPATCHER_BROKER_KEY", BROKER_KEY),
                        ("SEARCH_URL", "http://search"), ("INTERNAL_SECRET", "s")):
        monkeypatch.setenv(name, value)
    now = utc_naive_now()
    async with pg_db() as s:
        s.add_all([InboxItemRow(source_kind="event", source_ref=str(n), source="telegram",
                                status="new", received_at=now, occurred_at=now, kind="message",
                                steps=[], updated_at=now) for n in (1, 2)])
        await s.commit()
        before = await _fingerprint(s)
    async with httpx.AsyncClient(transport=_search()) as search, \
            broker_http(BROKER_KEY, transport=_broker()) as broker:
        ports = service.build_ports(search, broker)
        await shadow.pass_once(ports, 0)
        await shadow.pass_once(ports, 0)
    async with pg_db() as s:
        assert await _fingerprint(s) == before
        rows = (await s.execute(sa_text(
            "SELECT reaction, sla_state, decided_by FROM dispatcher_shadow ORDER BY item_id"))).all()
    assert [tuple(r) for r in rows] == [
        ("reply_needed", "in_time", "queue:agent.server-dispatcher@1/1")] * 2


async def test_shadow_writes_only_its_own_table_pg(pg_db):
    """Тот же проход с моделью, которая падает: входящее всё равно в замере, чужие таблицы целы."""
    from server_dispatcher import shadow
    from server_dispatcher.context_client import ContextResult
    from server_dispatcher.decide import Ports
    from server_dispatcher.owner_rules import load_owner_rules
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.timeutil import utc_naive_now

    class Context:
        async def event(self, event_id, budget_ms):
            return ContextResult({"thread": [{"text": "x"}], "degraded": False}, "ok")

    class Queue:
        queue = "agent.server-dispatcher"

        async def ask(self, messages, deadline_s, idem_key):
            raise RuntimeError("broker client bug")

    now = utc_naive_now()
    async with pg_db() as s:
        s.add(InboxItemRow(source_kind="event", source_ref="1", source="telegram", status="new",
                           received_at=now, occurred_at=now, kind="message", steps=[], updated_at=now))
        await s.commit()
        before = await _fingerprint(s)
    ports = Ports(context=Context(), queue=Queue(), owner_rules=load_owner_rules,
                  clock=lambda: now + timedelta(seconds=3))
    await shadow.pass_once(ports, 0)
    async with pg_db() as s:
        assert await _fingerprint(s) == before
        row = (await s.execute(sa_text(
            "SELECT reaction, sla_state, decided_by FROM dispatcher_shadow"))).one()
    assert tuple(row) == ("needs_owner", "breach_model", "rule:error")
