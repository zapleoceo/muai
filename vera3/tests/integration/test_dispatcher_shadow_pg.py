"""Миграция 105 и тень D1 на живом Postgres: идемпотентна, совпадает с моделью, пишет только свою таблицу."""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATION = Path(__file__).resolve().parents[2] / "infra" / "migrations" / "105_dispatcher_shadow.sql"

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
    from server_dispatcher import (
        owner_rules,  # noqa: F401 — console_prefs и console_studio_items в схеме
    )
    from vera_shared.db import models_dispatcher, models_inbox  # noqa: F401
    from vera_shared.db.engine import close_engine, get_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    async with get_engine().begin() as conn:
        await conn.execute(sa_text("DROP TABLE IF EXISTS dispatcher_shadow"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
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


class _Context:
    async def event(self, event_id, budget_ms):
        from server_dispatcher.context_client import ContextResult
        return ContextResult({"thread": [], "degraded": False}, "ok")


class _Queue:
    queue = "agent.server-dispatcher"

    def __init__(self):
        self.calls = 0

    async def ask(self, messages, deadline_s, idem_key):
        from server_dispatcher.queue_client import QueueResult
        self.calls += 1
        return QueueResult("ok", 10, text=VERDICT, route={"queue": self.queue, "version": 1,
                                                          "steps": [{"model": "m"}]})


VERDICT = '{"reaction": "reply_needed", "summary": "s", "reason": "r", "confidence": 0.5}'


async def test_shadow_writes_only_its_own_table_pg(pg_db):
    from server_dispatcher import shadow
    from server_dispatcher.decide import Ports
    from server_dispatcher.owner_rules import load_owner_rules
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    async with pg_db() as s:
        s.add_all([InboxItemRow(source_kind="event", source_ref=str(n), source="telegram",
                                status="new", received_at=now, occurred_at=now, kind="message",
                                steps=[], updated_at=now) for n in (1, 2)])
        await s.commit()
        before = await _fingerprint(s)
    queue = _Queue()
    ports = Ports(context=_Context(), queue=queue, owner_rules=load_owner_rules,
                  clock=lambda: now + timedelta(seconds=3))
    await shadow.pass_once(ports, 0)
    await shadow.pass_once(ports, 0)
    async with pg_db() as s:
        assert await _fingerprint(s) == before
        rows = (await s.execute(sa_text(
            "SELECT reaction, decision_ms, sla_state, decided_by FROM dispatcher_shadow"
            " ORDER BY item_id"))).all()
    assert [tuple(r) for r in rows] == [
        ("reply_needed", 3000, "in_time", "queue:agent.server-dispatcher@1/1")] * 2
    assert queue.calls == 2
