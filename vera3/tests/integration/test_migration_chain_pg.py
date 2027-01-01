"""Пустая база → все миграции по порядку → та же схема, что ждёт код.

Остальные тесты строят таблицы из ORM и не заметят забытую миграцию: на проде это UndefinedColumn.
"""
from __future__ import annotations

import importlib
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
VERA3 = Path(__file__).resolve().parents[2]
MIGRATIONS = VERA3 / "infra" / "migrations"
BASE = (VERA3 / "infra" / "sql" / "graph_substrate.sql", Path(__file__).with_name("schema_before_002.sql"))
PSQL = shutil.which("psql") or shutil.which("psql", path=os.environ.get("PGBIN"))

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.skipif(PSQL is None and not os.environ.get("CI"), reason="нужен psql (в CI есть всегда)"),
    pytest.mark.asyncio,
]

# Таблицы, с которыми код работает прямым SQL, без моделей ORM.
RAW_SQL_TABLES = {
    "event_chunk_embeddings", "schema_migrations", "mcp_request_log", "office_notice", "office_notice_permits",
    "fin_accounts", "fin_auto_journal", "fin_balances", "fin_explain_rules", "fin_explanations", "fin_obligation_sources",
    "fin_obligations", "fin_parties", "fin_plan_items", "fin_records", "fin_sync_state", "fin_transactions",
    "fin_tx_links", "financier_runs", "financier_seen", "financier_suggestions",
    "knowledge_changes", "knowledge_cursors", "knowledge_events", "knowledge_fact_runs", "knowledge_facts",
    "knowledge_queue", "nas_delivery",
    "office_executor_account_backup",  # снимок аккаунтов, убранных 167, для возврата
    "wiki_attachments", "wiki_journal", "wiki_note_versions", "wiki_notes", "wiki_sections",
    "hub_agents_pre103",  # копия hub_agents, которую 103 оставляет для отката
    "dispatcher_shadow",  # тень диспетчера удалена (DEC-17), данные остались
}
# Законные расхождения колонок: «таблица.колонка» → (в миграциях, в ORM, причина). None — колонки нет.
KNOWN = {
    "app_control.key": ("text not null", "character varying(64) not null", "009 завела text, он шире"),
    "app_control.updated_at": ("timestamp with time zone not null", "timestamp without time zone not null", "009 завела timestamptz"),
    "entity_nicknames.reason": ("text not null", "character varying not null", "в Postgres одно и то же"),
    "merge_suggestions.confidence": ("real not null", "double precision not null", "016 завела real, точности хватает"),
    "voice_command_queue.confidence": ("real", "double precision", "035 завела real, точности хватает"),
    "relationships.derived_from_event_id": ("integer", "bigint", "создана int до 002; номера событий далеки от предела"),
    "event_embeddings.embedding_vec": ("halfvec(1024) not null", None, "у SQLite нет halfvec, пишется прямым SQL"),
    "events.embedding_voyage_3": ("jsonb", None, "осталась от схемы до 002, код не читает"),
    "events.graphiti_episode_uuid": ("character varying(36)", None, "осталась от снятого графа Graphiti"),
}

COLUMNS = """
    SELECT c.relname || '.' || a.attname AS name,
           format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END AS type
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
      AND a.attnum > 0 AND NOT a.attisdropped"""


def _models() -> Iterator[str]:
    """Модули всех пакетов, где объявлены модели: забытый импорт спрятал бы таблицу от сравнения."""
    for root in (VERA3 / "shared", *sorted(VERA3.glob("services/*/src"))):
        for file in sorted(root.rglob("*.py")):
            if "__tablename__ =" in file.read_text(encoding="utf-8"):
                yield ".".join(file.relative_to(root).with_suffix("").parts)


def _psql(dsn: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PSQL or "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", dsn, *args],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


@pytest_asyncio.fixture
async def databases() -> AsyncIterator[tuple[str, str]]:
    """Две пустые базы рядом с тестовой: под миграции и под ORM."""
    import asyncpg

    url = make_url(TEST_DB_URL).set(drivername="postgresql")
    names = [f"{url.database}_chain", f"{url.database}_orm"]
    admin = await asyncpg.connect(url.render_as_string(hide_password=False))
    try:
        for name in names:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
            await admin.execute(f'CREATE DATABASE "{name}"')
        yield tuple(url.set(database=name).render_as_string(hide_password=False) for name in names)
        for name in names:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()


def _apply_chain(dsn: str) -> None:
    for file in (*BASE, *sorted(MIGRATIONS.glob("*.sql"), key=lambda path: path.name)):
        done = _psql(dsn, "-f", str(file))
        if "concurrently updated" in done.stderr:   # роль vera_ro (037) общая для сервера, её правит и соседний процесс
            done = _psql(dsn, "-f", str(file))
        assert done.returncode == 0, f"{file.name}: {done.stderr[-2000:]}"


async def _columns(dsn: str) -> dict[str, str]:
    import asyncpg

    db = await asyncpg.connect(dsn)
    try:
        return {row["name"]: row["type"] for row in await db.fetch(COLUMNS)}
    finally:
        await db.close()


async def test_migrations_from_scratch_give_the_schema_the_code_expects(databases):
    from vera_shared.db.engine import Base

    chain, orm = databases
    _apply_chain(chain)
    for module in _models():
        importlib.import_module(module)
    engine = create_async_engine(orm.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()

    migrated, expected = await _columns(chain), await _columns(orm)
    raw = {name for name in migrated if name.split(".")[0] in RAW_SQL_TABLES}
    assert {name.split(".")[0] for name in raw} == RAW_SQL_TABLES, "в списке таблица, которой нет в миграциях"
    assert not {name.split(".")[0] for name in expected} & RAW_SQL_TABLES, "у таблицы появилась модель, уберите её из списка"
    names = (migrated.keys() | expected.keys()) - raw
    found = {name: (migrated.get(name), expected.get(name)) for name in names
             if migrated.get(name) != expected.get(name)}
    # Равенство в обе стороны: исчезнувшее расхождение тоже надо убрать из списка.
    assert found == {name: (left, right) for name, (left, right, _) in KNOWN.items()}
