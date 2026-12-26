"""SQL ускорения живого поиска на Postgres (08.12.2026): account через `IN` вместо
ILIKE, ранг полнотекста после фильтра людей, деградация по бюджету, account из
рекурсивного обхода индекса. На SQLite этот SQL не исполняется. Данные синтетические."""
from __future__ import annotations

import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text as sa_text
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import (  # noqa: F401
        models,
        models_graph,
        models_links,
        models_sources,
    )
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _events(get_session, rows: list[tuple[str, str, int]]) -> list[int]:
    """(account, текст, сколько часов назад) → id."""
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    ids = []
    async with get_session() as s:
        for i, (account, content, hours_ago) in enumerate(rows):
            ev = EventRow(source="gmail", source_event_id=f"lat{i}", category="mail",
                          account=account, content_text=content,
                          occurred_at=now - timedelta(hours=hours_ago), received_at=now,
                          triage_status="done")
            s.add(ev)
            await s.flush()
            ids.append(ev.id)
    return ids


async def _author(get_session, event_ids: list[int]) -> int:
    from vera_shared.graph import repo

    person = await repo.upsert_entity(type="person", name="Автор Тестов", source="telegram",
                                      identifier="user:777")
    async with get_session() as s:
        for eid in event_ids:
            await s.execute(sa_text(
                "INSERT INTO event_entities (event_id, entity_id, role, source_of_link, "
                "confidence, token, scope_ok) "
                "VALUES (:e, :p, 'author', 'manual', 1.0, '', TRUE)"), {"e": eid, "p": person})
    return person


@pytest.mark.asyncio
async def test_matching_accounts_come_from_the_index_walk(pg_db):
    from brain_search.accounts import fetch_matching_accounts

    await _events(pg_db, [("petrov_d@itstep.org", "a", 1), ("ops@veranda.my", "b", 1),
                          ("petrov_d@itstep.org", "c", 2), ("userbot", "d", 1)])
    async with pg_db() as s:
        assert await fetch_matching_accounts(s, ["ItStep"]) == ["petrov_d@itstep.org"]
        assert await fetch_matching_accounts(s, ["бали"]) == []


@pytest.mark.asyncio
async def test_account_match_without_shared_words_still_comes_first(pg_db):
    from brain_search.retrieval import fetch_candidates

    ids = await _events(pg_db, [("petrov_d@itstep.org", "invoice attached", 5),
                                ("userbot", "оплата за курс", 1)])
    found = await fetch_candidates(ts_query="оплата:*", acc_words=["itstep"], time_range=None,
                                   project=None, q_vec=None, limit=15)
    assert [r.id for r in found.rows] == [ids[0], ids[1]]
    assert found.rows[1].rank > 0


@pytest.mark.asyncio
async def test_rank_is_computed_after_the_people_filter(pg_db):
    from brain_search.retrieval import fetch_candidates
    from brain_search.retrieval_filters import LinkScope
    from vera_shared.links.filters import EventFilter

    ids = await _events(pg_db, [("userbot", "аренда виллы", 1), ("userbot", "аренда офиса", 2),
                                ("userbot", "аренда машины", 3)])
    person = await _author(pg_db, [ids[1]])
    found = await fetch_candidates(
        ts_query="аренда:*", acc_words=[], time_range=None, project=None, q_vec=None,
        limit=15, links=LinkScope(EventFilter(author_ids=(person,))))
    assert [r.id for r in found.rows] == [ids[1]]
    assert found.rows[0].rank > 0


@pytest.mark.asyncio
async def test_fts_over_budget_degrades_to_recent_rows(pg_db, monkeypatch):
    from brain_search import retrieval, retrieval_primary
    from brain_search.budget import SearchBudget

    ids = await _events(pg_db, [("userbot", "аренда", 1), ("userbot", "другое", 2)])
    monkeypatch.setattr(retrieval_primary, "fts_match_sql",
                        lambda param="tsq": "(pg_sleep(0.3) IS NOT NULL)")
    found = await retrieval.fetch_candidates(
        ts_query="аренда:*", acc_words=[], time_range=None, project=None,
        q_vec=None, limit=15, budget=SearchBudget(fts_timeout_ms=100))
    assert found.mode == "recent"
    assert [r.id for r in found.rows] == ids


@pytest.mark.asyncio
async def test_frequent_term_is_estimated_by_the_planner_and_dropped(pg_db):
    """EXPLAIN с привязанным параметром через asyncpg и статистика GIN-выражения:
    слово из каждой строки уходит из запроса, редкое остаётся (прод 12.12.2026,
    «такое» → `так:*`)."""
    from brain_search.frequent_terms import drop_frequent_terms

    await _events(pg_db, [("userbot", f"такое сообщение номер {i}", 1) for i in range(199)]
                  + [("userbot", "такое wizardium", 1)])
    async with pg_db() as s:
        await s.execute(sa_text(
            "CREATE INDEX IF NOT EXISTS ix_events_fts_russian "
            "ON events USING gin (to_tsvector('russian', content_text))"))
        await s.execute(sa_text("ANALYZE events"))
    assert await drop_frequent_terms("такое:* | wizardium:*") == "wizardium:*"
    assert await drop_frequent_terms("wizardium:* | номер:*") == "wizardium:*"
