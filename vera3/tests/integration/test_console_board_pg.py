"""Доска пульта на живом Postgres: `board_rows` и `attention_map` одним `UNION ALL`.

UNION собирает журнал (jsonb `data`, bigint `id`) с агрегатами вопросов, где на их месте
литералы и NULL. Типы такого UNION выводит только Postgres; на SQLite юнит-тесты этого
не проверяют. В CI Postgres поднимается сервисом (deploy.yml); локально:
docker run -p 5433:5432 -e POSTGRES_PASSWORD=test pgvector/pgvector:pg16
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import event

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield engine
    await close_engine()


async def _seed() -> None:
    from dashboard.tasks_service import owner_pause
    from vera_shared.room import questions, tasks

    async def held(task_id: str) -> int:
        claim = await tasks.claim(room="main", task_id=task_id, agent="claude",
                                  lease_seconds=900, title=task_id)
        return claim["fencing_token"]

    await held("T-work")
    asked = await held("T-ask")
    await questions.ask(room="main", task_id="T-ask", agent="claude", fencing_token=asked,
                        question="Какой домен?")
    answered = await held("T-answered")
    q = await questions.ask(room="main", task_id="T-answered", agent="claude",
                            fencing_token=answered, question="Какой порт?")
    await questions.answer(room="main", task_id="T-answered", qid=q["qid"], text="8443")
    await held("T-paused")
    await owner_pause("main", "T-paused", "жду", paused=True)
    done = await held("T-done")
    await tasks.release(room="main", task_id="T-done", agent="claude", fencing_token=done,
                        status="done")


async def test_board_attention_union_runs_on_postgres(pg_db):
    from dashboard.tasks_board import load_board
    from dashboard.tasks_service import load_tabs
    from vera_shared.timeutil import utc_naive_now

    await _seed()
    seen: list[str] = []

    def record(conn, cursor, sql, *args) -> None:
        seen.append(sql)

    event.listen(pg_db.sync_engine, "before_cursor_execute", record)
    try:
        now = utc_naive_now()
        board = await load_board(now)
    finally:
        event.remove(pg_db.sync_engine, "before_cursor_execute", record)

    states = {i.row.task_id: i.attention.state for items in board.tabs.values() for i in items}
    assert states == {"T-work": "in_progress", "T-ask": "needs_owner", "T-answered": "answered",
                      "T-paused": "paused", "T-done": "done"}
    assert [i.row.task_id for i in board.recent_done] == ["T-done"]
    assert sum("UNION ALL" in sql for sql in seen) == 1
    assert sum("room_task" in sql for sql in seen) == 2
    legacy = await load_tabs(now)
    assert {i.row.task_id: i.attention for v in legacy.values() for i in v} == \
        {i.row.task_id: i.attention for v in board.tabs.values() for i in v}
