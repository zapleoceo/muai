"""Quoted FTS on existing local/test PostgreSQL; only temporary synthetic rows."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                               reason="Requires an existing local PostgreSQL test database")

SHORT = '"amber otter lantern"'
LONG = ('Find the exact phrase "amber otter lantern" in Synthetic Cedar chat '
        'on 2026-10-04. Show the message and correct author attribution; '
        'distinguish participant speech from the owner and nearby messages.')
DISTRACTOR = ('Synthetic Cedar chat: show message author attribution, distinguish '
              'participant speech from owner and nearby messages. Search exact phrase.')


@pytest_asyncio.fixture
async def quote_pg_events(monkeypatch):
    url = make_url(os.environ["TEST_DATABASE_URL"])
    assert url.host in {"localhost", "127.0.0.1", "::1"}
    assert url.database and "test" in url.database.lower()
    assert url.drivername == "postgresql+asyncpg"
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("""
                CREATE TEMP TABLE events (
                    id bigint PRIMARY KEY, source text, source_event_id text,
                    occurred_at timestamp, content_text text, transcript_text text,
                    importance integer, account text, nature text,
                    triage_status text, project text, metadata jsonb
                ) ON COMMIT DROP
            """))
            base = {"source": "telegram", "account": "test-account", "status": "done",
                    "at": datetime(2026, 10, 4, 12), "body": "amber otter lantern"}
            rows = [{"id": 900101}]
            rows += [{"id": 900200 + i, "body": DISTRACTOR} for i in range(12)]
            rows += [{"id": 900301, "account": "other-account"},
                     {"id": 900302, "source": "gmail"},
                     {"id": 900303, "status": "hidden"},
                     {"id": 900304, "at": datetime(2026, 10, 5, 12)}]
            rows += [
                {"id": 900401, "body": "Перебудувати чергу дзвінків менеджерів",
                 "at": datetime(2026, 10, 4, 12, 30)},
                {"id": 900402, "body": "Перебудувати іншу чергу дзвінків менеджерів"},
                {"id": 900403, "source": "gmail", "account": "mail-account",
                 "body": "Your assessment is still open"},
                {"id": 900404, "source": "gmail", "account": "other-account",
                 "body": "Your assessment is still open"},
                {"id": 900405, "body": "Unrelated call summary",
                 "transcript": "other words " * 500
                               + "Then the cobalt heron lantern appeared after lunch"},
                {"id": 900406, "body": "Another unrelated summary",
                 "transcript": "The managers called clients"},
                # словоформа внутри секрета: вырезка не должна начинаться с неё
                {"id": 900407, "body": "Third unrelated summary",
                 "transcript": "other words " * 300 + "".join(('the password: ', 'falcons-', 'Zk9synth', 'etic77', ' was sent'))},
                # длинный ключ между меткой и фразой сжимается маской
                {"id": 900408, "body": "Fourth unrelated summary",
                 "transcript": "other words " * 300 + "password: Zk9synthetic88 eyJ" + "a1B2" * 400
                               + ".eyJ" + "c3D4" * 100 + ".sign12345 the walrus compass arrived"},
                # слово запроса раньше фразы: вырезка берётся у фразы
                {"id": 900409, "body": "Fifth unrelated summary",
                 "transcript": "Менеджер пришёл. " + "other words " * 300 + "менеджеры позвонили клиенту"},
            ]
            await conn.execute(text("""
                INSERT INTO events
                    (id, source, source_event_id, occurred_at, content_text,
                     transcript_text, importance, account, triage_status, metadata)
                VALUES (:id, :source, :external_id, :at, :body,
                        :transcript, 50, :account, :status, '{}')
            """), [base | row | {"external_id": str(row["id"]),
                                   "transcript": row.get("transcript")}
                   for row in rows])

            @asynccontextmanager
            async def session():
                async with AsyncSession(bind=conn) as db:
                    yield db

            async def no_embed(_question):
                return None

            from brain_search import pipeline, retrieval, transcripts
            monkeypatch.setattr(retrieval, "get_session", session)
            monkeypatch.setattr(transcripts, "get_session", session)
            monkeypatch.setattr(pipeline, "embed_query", no_embed)
            yield
            await conn.rollback()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("limit", [3, 10])
@pytest.mark.asyncio
async def test_context_preserves_quote_with_source_account_day_scope(quote_pg_events, limit):
    from brain_search.pipeline import query_terms, search_ranked
    from brain_search.query_parse import parse_time_range, resolve_project
    from brain_search.retrieval_filters import LinkScope
    from vera_shared.links.filters import EventFilter

    scope = LinkScope(EventFilter(source="telegram", account="test-account",
                                 start=datetime(2026, 10, 3, 17),
                                 end=datetime(2026, 10, 4, 17)))
    results = {}
    diagnostics = {}
    for label, question in (("short", SHORT), ("long", LONG)):
        found, ranked = await search_ranked(question, limit=limit, source="telegram",
                                           links=scope, time_range=parse_time_range(question),
                                           project=resolve_project(question))
        results[label] = [row.id for _, row in ranked]
        diagnostics[label] = {"mode": found.mode, "terms": query_terms(question),
                              "candidates": [row.id for row in found.rows]}
    assert results["short"] == [900101], diagnostics
    assert results["long"] == results["short"], diagnostics


@pytest.mark.parametrize(("question", "source", "account", "expected"), [
    ('Найди фразу «Перебудувати чергу дзвінків менеджерів»',
     "telegram", "test-account", [900401]),
    ('Find phrase "assessment is still open"', "gmail", "mail-account", [900403]),
    ('Find phrase "phrase absent from messages"', "telegram", "test-account", []),
])
@pytest.mark.asyncio
async def test_explicit_phrase_is_contiguous_and_scoped(
    quote_pg_events, question, source, account, expected,
):
    from brain_search.pipeline import search_ranked
    from brain_search.retrieval_filters import LinkScope
    from vera_shared.links.filters import EventFilter

    scope = LinkScope(EventFilter(source=source, account=account,
                                 start=datetime(2026, 10, 3, 17),
                                 end=datetime(2026, 10, 4, 17)))
    found, ranked = await search_ranked(question, limit=3, source=source, links=scope)
    assert found.mode == "phrase"
    assert [row.id for _, row in ranked] == expected


@pytest.mark.asyncio
async def test_transcript_only_phrase_reaches_synthesis_context(quote_pg_events):
    from brain_search.models import SearchResult
    from brain_search.pipeline import search_ranked
    from brain_search.retrieval_filters import LinkScope
    from brain_search.scoring import score_rows
    from brain_search.synthesis import build_context
    from vera_shared.links.filters import EventFilter

    scope = LinkScope(EventFilter(source="telegram", account="test-account"))
    found, ranked = await search_ranked('Find phrase "cobalt heron lantern"',
                                        limit=3, source="telegram", links=scope)
    assert found.mode == "phrase" and [row.id for _, row in ranked] == [900405]
    assert "cobalt heron lantern" in ranked[0][1].content_text
    scored = score_rows(found.rows, None, [])
    result = SearchResult(score=scored[0][0], **scored[0][1])
    context = build_context([result], {row.id: row for row in found.rows})
    assert "cobalt heron lantern" in context

    fallback, fallback_ranked = await search_ranked('Find phrase "manager called"',
                                                    limit=3, source="telegram", links=scope)
    assert fallback.mode == "phrase" and [row.id for _, row in fallback_ranked] == [900406]
    # служебные знаки ts_headline в выдачу не попадают
    assert fallback_ranked[0][1].content_text == "Transcript: The managers called clients"


@pytest.mark.parametrize(("phrase", "event_id", "seen"), [
    ("falcon", 900407, "password: [скрыто] was sent"),
    ("walrus compass", 900408, "[скрыто] the walrus compass arrived"),
    ("менеджер позвонил", 900409, "менеджеры позвонили клиенту"),
])
@pytest.mark.asyncio
async def test_transcript_is_masked_whole_before_the_excerpt(quote_pg_events, phrase, event_id, seen):
    from brain_search.pipeline import search_ranked
    from brain_search.retrieval_filters import LinkScope
    from vera_shared.links.filters import EventFilter

    scope = LinkScope(EventFilter(source="telegram", account="test-account"))
    _found, ranked = await search_ranked(f'Find phrase "{phrase}"', limit=3, source="telegram", links=scope)
    assert [row.id for _, row in ranked] == [event_id]
    content = ranked[0][1].content_text
    assert seen in content and "Zk9synthetic" not in content
