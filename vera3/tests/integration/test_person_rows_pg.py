"""Пул человека из вопроса на Postgres: тот же контракт допустимых строк, что у основной выборки."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text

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


async def _person(get_session, name: str, texts: list[str], *, source: str = "telegram",
                  identifier: str | None = None) -> tuple[int, list[int]]:
    """Человек и его события; id растут по порядку — последнее самое свежее."""
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_links import EventEntityRow
    from vera_shared.graph import repo

    person = await repo.upsert_entity(type="person", name=name, source=source,
                                      identifier=identifier or f"user:{name}", attributes={})
    ids = []
    async with get_session() as s:
        for i, content in enumerate(texts):
            row = EventRow(source="telegram", source_event_id=f"{name}{source}{i}",
                           content_text=content, entity_hints=[], triage_status="done",
                           occurred_at=IN_RANGE + timedelta(hours=i))
            s.add(row)
            await s.flush()
            s.add(EventEntityRow(event_id=row.id, entity_id=person, role="author",
                                 source_of_link="test", confidence=1.0, scope_ok=True))
            ids.append(row.id)
    return person, ids


async def test_word_hits_do_not_push_out_recent_events(pg_db, monkeypatch):
    from brain_search import person_rows

    person, ids = await _person(pg_db, "Лиза Ветрова", [
        "договор старый", "договор новый", "привет", "спасибо", "пока"])
    monkeypatch.setattr(person_rows, "RECENT", 3)
    monkeypatch.setattr(person_rows, "HITS", 1)
    async with pg_db() as s:
        rows = await person_rows.fetch_person_rows(s, [person], ts_query="договор:*", q_vec=None)
    # все три свежих и самое новое из совпавших по слову
    assert {r.id for r in rows} == set(ids[1:])
    assert {r.id for r in rows if r.rank} == {ids[1]}


async def _resolve(get_session, question: str) -> list[int]:
    from brain_search.context.deadline import Deadline
    from brain_search.person_scope import resolve_people

    async with get_session() as s:
        return await resolve_people(s, question, Deadline(5000))


async def test_names_are_matched_as_whole_words_in_postgres(pg_db):
    three = ["раз", "два", "три"]
    slava, _ = await _person(pg_db, "Слава Ветров", three)
    await _person(pg_db, "Slack Vetrov", three)
    fedor, _ = await _person(pg_db, "Фёдор Соловьёв", three)
    oleg, _ = await _person(pg_db, "Oleg Snegov", three)
    assert await _resolve(pg_db, "что писал Слава Ветров") == [slava]
    assert await _resolve(pg_db, "о чём договорились со Славой Ветровым") == [slava]
    assert await _resolve(pg_db, "письма от Федора Соловьева") == [fedor]
    assert await _resolve(pg_db, "письма от Соловьёва") == [fedor]
    assert await _resolve(pg_db, "что решили с Олегом Снеговым") == [oleg]
    assert await _resolve(pg_db, "письма от Ветрова") == []         # подходят двое
    assert await _resolve(pg_db, "письма от Соловьёвских") == []


async def test_one_person_in_two_entities_and_namesakes(pg_db):
    from vera_shared.graph.suggestions import reject_pair

    three = ["раз", "два", "три"]
    chat, _ = await _person(pg_db, "Вадим Ветров", three, identifier="user:5")
    mail, _ = await _person(pg_db, "Vadim Vetrov", three, source="gmail",
                            identifier="vadim@example.com")
    assert set(await _resolve(pg_db, "что писал Вадим Ветров")) == {chat, mail}
    await reject_pair(chat, mail, "разные люди")
    assert await _resolve(pg_db, "что писал Вадим Ветров") == []

    await _person(pg_db, "Анна Снегова", three, identifier="user:6")
    await _person(pg_db, "Анна Снегова", three, identifier="user:7")
    assert await _resolve(pg_db, "что писала Анна Снегова") == []


@pytest.mark.parametrize("fts_timeout_ms", [200, None])
async def test_locked_table_does_not_hold_the_search(pg_db, monkeypatch, fts_timeout_ms):
    """Потолок живого вызова и lock_timeout обычного: поиск продолжается без человека."""
    from brain_search.budget import SearchBudget
    from brain_search.person_search import person_pool
    from vera_shared.db import vectors

    _, ids = await _person(pg_db, "Лиза Ветрова", ["раз", "два", "три"])
    question = "что писала Лиза Ветрова"
    budget = SearchBudget(fts_timeout_ms=fts_timeout_ms)
    if fts_timeout_ms is None:
        monkeypatch.setattr(vectors, "LOCK_TIMEOUT_MS", 200)
    found = await person_pool(question, ts_query="", q_vec=None, budget=budget)
    assert {r.id for r in found} == set(ids)
    async with pg_db() as holder:
        await holder.execute(text("LOCK TABLE event_entities IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()
        assert await person_pool(question, ts_query="", q_vec=None, budget=budget) == []
        assert time.monotonic() - started < 3
