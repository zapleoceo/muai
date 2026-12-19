"""Миграция 099 (O1) на живом Postgres: идемпотентна, совпадает с моделью, шаг один на якорь."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATION = Path(__file__).resolve().parents[2] / "infra" / "migrations" / "099_office_discipline.sql"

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
    from vera_shared.db import models_office_discipline  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_099_is_idempotent_and_keeps_one_step_per_anchor(pg_db):
    from vera_shared.db.engine import get_engine
    from vera_shared.room import discipline_repo

    async with get_engine().begin() as conn:
        await conn.execute(sa_text("DROP TABLE IF EXISTS office_discipline_log"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        assert (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = '099_office_discipline'"
        ))).scalar_one() == 1
        with pytest.raises(IntegrityError, match="ck_office_discipline_step"):
            async with conn.begin_nested():
                await conn.execute(sa_text(
                    "INSERT INTO office_discipline_log (room, task_id, rule, step, anchor, mode,"
                    " decided_at) VALUES ('main', 't', 'lazy', 'ping', now(), 'on', now())"))
    anchor = datetime(2026, 12, 19, 10, 0)
    values = {"room": "main", "task_id": "t", "rule": "lazy", "step": "nudge", "anchor": anchor,
                  "mode": "shadow", "decided_at": anchor, "data": {}}
    async with pg_db() as s:
        assert await discipline_repo.record_step(s, **values) is True
        assert await discipline_repo.record_step(s, **values) is False
        assert await discipline_repo.done_steps(s, "main", "t", "lazy", anchor, "shadow") == {
            "nudge": anchor}
        assert await discipline_repo.done_steps(s, "main", "t", "lazy", anchor, "on") == {}
        assert await discipline_repo.record_step(s, **{**values, "mode": "on"}) is True
