"""PostgreSQL: one operation goes through the real engine once and leaves no texts, with the tables of 108 and 127."""
from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime

import asyncpg
import pytest
import pytest_asyncio
import vera_shared.db.engine as engine_mod
from dashboard.console.department import store
from dashboard.console.financier import resume, service
from dashboard.console.financier.tools import Ctx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_department_runs_migration_pg import _sql as migration
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    _apply,
    _url,
    _whole,
    db,
)

pytestmark = pytest.mark.asyncio
REFS = {"mono:mine"}
QUEUE = "agent.office.finance"
SONNET = "claude-sub/claude-sonnet-5-5"
LEDGER = """
CREATE TABLE fin_accounts (id bigint PRIMARY KEY, name text, provider_ref text, currency text);
CREATE TABLE fin_transactions (id bigint PRIMARY KEY, account_id bigint, op_type varchar(32), at timestamptz, day date,
  amount numeric(38, 8), currency varchar(16), counterparty_raw text, description text);
INSERT INTO fin_accounts VALUES (1, 'Mine', 'mono:mine');
INSERT INTO fin_transactions VALUES (1, 1, 'statement', now(), current_date, -777.125, 'UAH', 'Secret Shop', NULL);
ALTER TABLE fin_transactions ADD COLUMN status text, ADD COLUMN explained_by text, ADD COLUMN explanation text,
  ADD COLUMN explained_at timestamp, ADD COLUMN updated_at timestamp;
"""
INBOX = """
CREATE TABLE inbox_items (id bigint PRIMARY KEY, tx_id bigint, summary text, status text, reaction text, source text,
  account text, source_ref text, source_kind text, task_id text, kv_receipt jsonb);
CREATE TABLE events (id bigint PRIMARY KEY, source text, account text, metadata jsonb, triage_status text, project text);
"""
REPLIES = ('{"tool":"owner.ask","args":{"question":"Secret Shop 777.125?"}}', '{"done":{"summary":"Secret Shop"}}')


@pytest_asyncio.fixture
async def ledger(db, monkeypatch) -> AsyncIterator[asyncpg.Connection]:  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    for name in ("084_console_studio_items.sql", "127_department_runs.sql"):
        await conn.execute(migration(name, schema))
    await conn.execute(LEDGER + INBOX)
    await _whole(conn, schema)
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    monkeypatch.setattr(engine_mod, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield conn
    finally:
        await engine.dispose()


@pytest.fixture
def broker(monkeypatch) -> list[dict]:
    # Пульт читает TOKEN_SECRET при импорте, в интеграционном прогоне его задаём сами.
    monkeypatch.setenv("TOKEN_SECRET", os.environ.get("TOKEN_SECRET") or "x" * 64)
    from dashboard.console import studio_broker
    from dashboard.console.department import roles
    from dashboard.console.financier import engine_role

    posts: list[dict] = []

    async def request(path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "key_tier": params["key_tier"]}
        if path == "jobs":
            posts.append(post)
            return {"job_id": len(posts)}
        if path == "models":
            return {"data": [{"id": SONNET, "owned_by": "claude-sub"}]}
        number = int(path.split("/")[1])
        return {"job_id": number, "status": "done", "text": REPLIES[number - 1], "provider": "claude-sub",
                "route": {"queue": QUEUE, "version": 1, "chosen": {"provider": "claude-sub", "model": SONNET}},
                "model_served": SONNET, "tokens_in": 10, "tokens_out": 1, "labels": posts[number - 1]["labels"]}

    async def context(_now):
        return Ctx(REFS, date.today(), texts=True)

    monkeypatch.setattr(studio_broker, "request", request)
    monkeypatch.setattr(service, "context", context)
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)
    monkeypatch.setattr(engine_role, "_next_pass", float("inf"))
    for name in ("FINANCIER", "FINANCIER_ENGINE"):
        monkeypatch.setenv(name, "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")
    monkeypatch.setenv("FINANCIER_NIGHT_HOUR", str((datetime.now(service.ZONE).hour + 12) % 24))
    return posts


async def _stored(conn: asyncpg.Connection) -> str:
    return json.dumps([[str(v) for v in row.values()] for table in ("runs", "steps", "calls")
                       for row in await conn.fetch(f"SELECT * FROM department_{table}")])


async def test_one_review_one_question_no_texts(ledger, broker):
    from dashboard.console.department import worker

    assert await service.cycle(datetime.now(UTC)) == ["daily"]
    assert await resume.pending_transactions() == [1]
    for _ in range(3):
        await worker.tick(schedule=False)
    assert "Secret Shop" in await _stored(ledger)
    await worker.tick(schedule=False)
    row, = await store.rows()
    assert row["state"] == "done" and row["spend"]["turns"] == len(broker) == 2
    stored = await _stored(ledger)
    assert "Secret" not in stored and "777.125" not in stored and "sonnet" in stored
    assert await ledger.fetchval("SELECT count(*) FROM department_calls WHERE request IS NULL AND reply IS NULL") == 2
    assert await ledger.fetchval("SELECT count(*) FROM financier_suggestions WHERE kind = 'question' AND tx_id = 1") == 1
    assert await ledger.fetchval("SELECT outcome FROM financier_seen WHERE subject = 'tx:1'") == "done"

    await service.cycle(datetime.now(UTC))
    await worker.tick(schedule=False)
    assert len(await store.rows()) == 1 and len(broker) == 2
    assert await ledger.fetchval("SELECT count(*) FROM financier_suggestions") == 1
