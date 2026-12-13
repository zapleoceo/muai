"""Пул человека из вопроса на Postgres: тот же контракт допустимых строк, что у основной выборки."""
from __future__ import annotations

import os
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

IN_RANGE = datetime(2026, 11, 10)
WINDOW = (datetime(2026, 11, 1), datetime(2026, 12, 1))
ITSTEP = SimpleNamespace(name="itstep")


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_graph, models_links  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _world(get_session) -> tuple[int, dict[str, int]]:
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_links import EventEntityRow
    from vera_shared.graph import repo

    person = await repo.upsert_entity(type="person", name="Лиза Ветрова", source="telegram",
                                      identifier="user:200", attributes={})
    # (имя, проект, дата, статус, nature, scope_ok); id растут по порядку — последние свежее
    shapes = [
        ("allowed", "itstep", IN_RANGE, "done", None, True),
        ("other_project", "veranda", IN_RANGE, "done", None, True),
        ("out_of_window", "itstep", datetime(2026, 9, 1), "done", None, True),
        ("hidden", "itstep", IN_RANGE, "hidden", None, True),
        ("link_out_of_scope", "itstep", IN_RANGE, "done", None, False),
        ("talk_with_vera", "itstep", IN_RANGE, "done", "conversation_with_me", True),
    ]
    ids: dict[str, int] = {}
    async with get_session() as s:
        for name, project, when, status, nature, _ok in shapes:
            row = EventRow(source="telegram", source_event_id=name, content_text=f"text {name}",
                           entity_hints=[], occurred_at=when, triage_status=status,
                           project=project, nature=nature)
            s.add(row)
            await s.flush()
            ids[name] = row.id
        for name, *_rest, ok in shapes:
            s.add(EventEntityRow(event_id=ids[name], entity_id=person, role="participant",
                                 source_of_link="test", confidence=1.0, scope_ok=ok))
    return person, ids


async def _pool(get_session, person: int, **scope) -> set[int]:
    from brain_search.person_rows import fetch_person_rows
    async with get_session() as s:
        rows = await fetch_person_rows(s, [person], ts_query="", q_vec=None, **scope)
    return {r.id for r in rows}


async def test_project_window_hidden_and_out_of_scope_links_never_enter_the_pool(pg_db):
    person, ids = await _world(pg_db)
    assert await _pool(pg_db, person, project=ITSTEP, time_range=WINDOW) == {ids["allowed"]}
    unscoped = await _pool(pg_db, person)
    assert unscoped == {ids["allowed"], ids["other_project"], ids["out_of_window"]}


async def test_contract_applies_before_the_pool_limit(pg_db, monkeypatch):
    from brain_search import person_rows

    person, ids = await _world(pg_db)
    # Пять более свежих событий недопустимы; при фильтре после LIMIT пул был бы пуст.
    monkeypatch.setattr(person_rows, "SCAN", 1)
    monkeypatch.setattr(person_rows, "RECENT", 1)
    assert await _pool(pg_db, person, project=ITSTEP, time_range=WINDOW) == {ids["allowed"]}
