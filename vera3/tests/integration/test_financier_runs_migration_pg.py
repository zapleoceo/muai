"""PostgreSQL: миграция 108 (таблицы Финансиста) идемпотентна и накатывается снова после отката; откат без
потери строк — пустые таблицы удаляет, с данными переносит целиком в отдельную схему; частичные индексы
не дают одной операции закрыть два платежа, а одному чеку — две операции."""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from dashboard.console.financier import deps, deps_io
from dashboard.console.studio_team import state as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _sql(path: Path, schema: str) -> str:
    text = "\n".join(line for line in path.read_text(encoding="utf8").splitlines() if not line.startswith("\\"))
    return text.replace("rollback_108", f"{schema}_rb").replace("public.", f"{schema}.")


def _url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    return url.replace("postgresql+asyncpg:", "postgresql:")


@pytest_asyncio.fixture
async def db() -> AsyncIterator[tuple[asyncpg.Connection, str]]:
    conn = await asyncpg.connect(_url())
    schema = f"fin108_{uuid.uuid4().hex[:8]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
        await conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, note text)")
        yield conn, schema
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP SCHEMA IF EXISTS {schema}_rb CASCADE")
        await conn.close()


async def _apply(conn: asyncpg.Connection, schema: str) -> None:
    await conn.execute(_sql(MIGRATIONS / "108_financier_runs.sql", schema))
    await conn.execute("INSERT INTO schema_migrations VALUES ('108_financier_runs', 't') ON CONFLICT DO NOTHING")


async def _whole(conn: asyncpg.Connection, schema: str) -> None:
    """Остальные таблицы Финансиста пустыми: код их больше не ищет (`schema.TABLES`). Уже созданные тестом не меняются."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS events (id bigint PRIMARY KEY, triage_status text, source text, account text,
          metadata jsonb, project text);
        CREATE TABLE IF NOT EXISTS fin_tx_links (tx_id bigint, event_id bigint, kind text);
        CREATE TABLE IF NOT EXISTS fin_balances (account_id bigint, day date, amount numeric(38, 8), estimated boolean);
        CREATE TABLE IF NOT EXISTS fin_sync_state (source text, scope text, endpoint text, cursor_ms bigint);""")
    for name in ("096_fx_rates", "098_event_money", "101_fin_obligations", "106_fin_explanations", "128_fin_explain_rule_source",
                 "133_fin_explain_rule_kind", "139_fin_auto_journal"):
        await conn.execute(_sql(MIGRATIONS / f"{name}.sql", schema))


async def _exists(conn: asyncpg.Connection, name: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)


@pytest.mark.asyncio
async def test_108_idempotent_and_rollback_keeps_rows(db):
    conn, schema = db
    await _apply(conn, schema)
    await _apply(conn, schema)
    await conn.execute("INSERT INTO financier_runs (kind, started_at, finished_at, status, summary)"
                       " VALUES ('nightly', now(), now(), 'ok', '{\"linked\": 3}')")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("INSERT INTO financier_runs (kind, started_at, finished_at, status)"
                           " VALUES ('hourly', now(), now(), 'ok')")
    await conn.execute(_sql(MIGRATIONS / "rollback/108_financier_runs.down.sql", schema))
    assert not await _exists(conn, f"{schema}.financier_runs")
    assert await conn.fetchval(f"SELECT summary->>'linked' FROM {schema}_rb.financier_runs") == "3"
    assert await conn.fetchval("SELECT count(*) FROM schema_migrations") == 0


@pytest.mark.asyncio
async def test_108_rollback_drops_empty_table(db):
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(_sql(MIGRATIONS / "rollback/108_financier_runs.down.sql", schema))
    for table in ("financier_runs", "financier_suggestions", "financier_seen"):
        assert not await _exists(conn, f"{schema}.{table}")
    assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = $1)", f"{schema}_rb")
    await _apply(conn, schema)  # снова после отката
    assert await _exists(conn, f"{schema}.financier_suggestions")


@pytest.mark.asyncio
async def test_financier_recovers_low_inbox_id_after_migration(db, monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    monkeypatch.setenv("FINANCIER", "off")  # счётчик без событий: в этой схеме у входящих нет полей карточки
    conn, schema = db
    await conn.execute(
        "CREATE TABLE inbox_items(id bigint PRIMARY KEY, tx_id bigint, summary text, status text, reaction text);"
        "INSERT INTO inbox_items VALUES (1,101,NULL,'decided','to_finance'),(3,103,NULL,'decided','to_finance'),"
        "(2,102,NULL,'decided','to_finance');"
        "ALTER TABLE inbox_items ADD source text, ADD account text, ADD source_ref text, ADD source_kind text;"
        "UPDATE inbox_items SET source_kind='event',source_ref='7' WHERE id=2;"
        "CREATE TABLE events(id bigint PRIMARY KEY, source text, account text, metadata jsonb);"
        "INSERT INTO events VALUES(7,'gmail','other',jsonb_build_object('to','payments+1@example.invalid'))")
    url = _url().replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)

    @asynccontextmanager
    async def session():
        async with factory.begin() as db_session:
            yield db_session

    monkeypatch.setattr(deps, "get_session", session)
    monkeypatch.setattr(deps_io, "get_session", session)
    monkeypatch.setattr(st, "get_session", session)
    try:
        await _apply(conn, schema)
        assert [item["id"] for item in await deps_io.finance_inbox(after_id=2)] == [1, 3]
        await conn.execute("INSERT INTO financier_seen VALUES ('inbox:1', 'fixture', 9, 'error', now())")
        assert [item["id"] for item in await deps_io.finance_inbox(after_id=2)] == [1, 3]  # сбой разбор не заканчивает
        assert await deps_io.inbox_count() == 2
        await conn.execute("UPDATE financier_seen SET outcome = 'done', attempts = 0 WHERE subject = 'inbox:1'")
        assert [item["id"] for item in await deps_io.finance_inbox(after_id=2)] == [3]
        assert await deps_io.inbox_count() == 1
    finally:
        await engine.dispose()


SUGGEST = ("INSERT INTO financier_suggestions (kind, key, tx_id, target_id, created_at) VALUES ($1, $2, $3, $4, now())"
           " ON CONFLICT DO NOTHING")


@pytest.mark.asyncio
async def test_108_suggestion_guards(db):
    conn, schema = db
    await _apply(conn, schema)
    assert await conn.execute(SUGGEST, "plan_paid", "1:31", 1, 31) == "INSERT 0 1"
    assert await conn.execute(SUGGEST, "plan_paid", "1:32", 1, 32) == "INSERT 0 0"  # операция — один платёж
    assert await conn.execute(SUGGEST, "plan_paid", "2:31", 2, 31) == "INSERT 0 0"  # платёж — одна операция
    assert await conn.execute(SUGGEST, "event_link", "1:77", 1, 77) == "INSERT 0 1"
    assert await conn.execute(SUGGEST, "event_link", "2:77", 2, 77) == "INSERT 0 0"  # чек — одна операция
    await conn.execute("UPDATE financier_suggestions SET status = 'rejected' WHERE key = '1:31'")
    assert await conn.execute(SUGGEST, "plan_paid", "1:31", 1, 31) == "INSERT 0 0"  # отказ помнится
    assert await conn.execute(SUGGEST, "plan_paid", "1:32", 1, 32) == "INSERT 0 1"
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(SUGGEST, "mark_paid", "x", 1, 1)


@pytest.mark.asyncio
async def test_postgres_event_before_posting(db, monkeypatch):
    from datetime import date, datetime

    from dashboard.console.financier import event_queue, event_review
    from dashboard.console.financier.gate import Engine
    from dashboard.console.financier.tools import Ctx
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.db.models_money import EventMoneyRow
    from vera_shared.inbox import clarification, policy

    conn, schema = db
    await _apply(conn, schema)
    await conn.execute("CREATE TABLE fin_tx_links(event_id bigint, tx_id bigint, kind text)")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (clarification, policy, event_queue, event_review, st):
        monkeypatch.setattr(module, "get_session", factory.begin)
    monkeypatch.setenv("FINANCIER", "on")
    try:
        async with engine.begin() as sql:
            for model in (EventRow, InboxItemRow, ConsoleStudioItemRow, EventMoneyRow):
                await sql.run_sync(model.__table__.create)
        now = datetime(2026, 12, 20)
        async with factory.begin() as session:
            session.add(EventRow(id=81, source="telegram", source_event_id="msg", occurred_at=now,
                                 project="personal", triage_status="done"))
            await session.flush()
            session.add(InboxItemRow(source_kind="event", source_ref="81", reaction="to_finance", status="decided"))
            session.add(EventMoneyRow(event_id=81, amount=25, currency="USD", occurred_at=now))
        ctx = Ctx(set(), date(2026, 12, 20))
        handed = await event_review.handover(81)
        assert isinstance(await event_review.question(handed.row, handed.policy, ctx), list)  # решает модель
        # Ответ модели записывает роль движка (`engine_role._decided`); её ходы — в test_financier_engine_pg.
        assert await event_review.save(handed.row, handed.policy, handed.previous, ("include", "verified"))
        assert (await event_review.handover(81)).decided
        assert await event_review.review_events(ctx, Engine(), 2, set()) == (0, 0)  # решено: к модели не идёт
        assert "verified" in (await event_queue.event_results([81]))[81]
    finally:
        await engine.dispose()
