"""Очередь пульта на живом Postgres: фильтр в SQL и проверка карточки по ключу."""
from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_graph, models_sources  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _seed(db, now) -> None:
    from vera_shared.db.models_room import RoomTaskRow

    cards = [("open-vera", "Vera", "open", 1), ("open-other", "sniffer", "open", 1),
             ("fresh-done", "muai", "done", 2), ("old-done", "vera", "done", 60),
             ("old-cancelled", None, "cancelled", 70)]
    async with db() as s:
        s.add_all(RoomTaskRow(room="main", task_id=key, title=key, created_by="codex", project=project,
                              status=status, created_at=now - timedelta(hours=hours),
                              updated_at=now - timedelta(hours=hours)) for key, project, status, hours in cards)
        await s.commit()


@pytest.mark.asyncio
async def test_queue_filters_in_postgres(pg_db):
    from dashboard.console.queue_view import queue_view

    now = utc_naive_now()
    await _seed(pg_db, now)

    async def keys(tab: str, **filters) -> list[str]:
        return [item.task_id for item in (await queue_view(tab, now, **filters)).items]

    assert await keys("done") == ["fresh-done", "old-done", "old-cancelled"]
    assert await keys("done", project="vera", ignore_project_case=True) == ["fresh-done", "old-done"]
    assert await keys("done", project="") == ["old-cancelled"]
    assert await keys("active", project="vera", ignore_project_case=True) == ["open-vera"]
    both = [*await keys("active", area="work"), *await keys("active", area="personal")]
    assert sorted(both) == ["open-other", "open-vera"]


async def _plans(db, call) -> list[str]:
    """Планы тех запросов к карточкам, которые на самом деле отправил `call`."""
    sent = []

    def keep(_conn, _cursor, statement, parameters, *_):
        if "FROM room_tasks" in statement:
            sent.append((statement, parameters))

    event.listen(Engine, "after_cursor_execute", keep)
    try:
        await call()
    finally:
        event.remove(Engine, "after_cursor_execute", keep)
    plans = []
    async with db() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        conn = await s.connection()
        for statement, parameters in sent:
            rows = await conn.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
            plans.append(json.dumps(rows.scalar_one()))
    return plans


@pytest.mark.asyncio
async def test_card_check_reads_only_the_primary_key(pg_db):
    from dashboard.tasks_service import task_exists

    await _seed(pg_db, utc_naive_now())
    assert await task_exists("main", "open-vera")
    assert not await task_exists("other", "open-vera")
    [plan] = await _plans(pg_db, lambda: task_exists("main", "open-vera"))
    assert "room_tasks_pkey" in plan


def _limits_tasks(node: dict) -> bool:
    # PostgreSQL can implement min(event.id) with Limit on the event index.
    # Only a Limit whose subtree reads room_tasks bounds the task selection.
    if node.get("Node Type") == "Limit" and _reads_tasks(node):
        return True
    return any(_limits_tasks(child) for child in node.get("Plans", []))


def _reads_tasks(node: dict) -> bool:
    return node.get("Relation Name") == "room_tasks" or any(
        _reads_tasks(child) for child in node.get("Plans", []))


@pytest.mark.asyncio
async def test_plans_of_the_queue_queries(pg_db, monkeypatch):
    from dashboard import tasks_repo
    from dashboard.console.queue_view import queue_view

    now = utc_naive_now()
    await _seed(pg_db, now)
    monkeypatch.setattr(tasks_repo, "CLOSED_LIMIT", 1)
    plans = await _plans(pg_db, lambda: queue_view("done", now, project="vera", ignore_project_case=True))
    assert sum(_limits_tasks(json.loads(plan)[0]["Plan"]) for plan in plans) == 2  # число архива и его страница
    assert len(plans) > 2                                     # открытые карточки архив не читают
    assert await _plans(pg_db, lambda: queue_view("work", now, "personal"))
