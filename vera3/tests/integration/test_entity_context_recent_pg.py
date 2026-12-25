"""recent_30d_messages на живом Postgres: карточка, в которую влит Telegram-аккаунт,
считает его сообщения — и только те, что вернул бы recent_events. Данные синтетические.
"""
from __future__ import annotations

import os
from datetime import timedelta

import pytest
import pytest_asyncio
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
        models_pair_roles,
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


async def _person(name: str, source: str, identifier: str) -> int:
    from vera_shared.graph import repo
    return await repo.upsert_entity(type="person", name=name, source=source,
                                    identifier=identifier)


async def _event(get_session, n: int, entity_id: int, *, days_ago: int = 1,
                 source: str = "telegram", status: str = "done", role: str = "author",
                 scope_ok: bool = True) -> None:
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_links import EventEntityRow

    at = utc_naive_now() - timedelta(days=days_ago)
    async with get_session() as s:
        event = EventRow(source=source, source_event_id=f"synthetic:{n}", content_text="x",
                         occurred_at=at, received_at=at, triage_status=status)
        s.add(event)
        await s.flush()
        s.add(EventEntityRow(event_id=event.id, entity_id=entity_id, role=role,
                             source_of_link="alias", scope_ok=scope_ok))


@pytest.mark.asyncio
async def test_merged_card_counts_only_what_recent_events_would_list(pg_db):
    from vera_shared.graph.dedup import get_entity_context
    from vera_shared.graph.merge import merge_entities
    from vera_shared.links.filters import EventFilter
    from vera_shared.links.read import filtered_events

    card = await _person("Synthetic Card", "gmail", "card@example.test")
    account = await _person("Synthetic Account", "telegram", "user:900000001")
    other = await _person("Synthetic Other", "telegram", "user:900000002")
    await _event(pg_db, 1, account, days_ago=1)
    await _event(pg_db, 2, account, days_ago=29, source="slack")
    await _event(pg_db, 3, account, days_ago=31)
    await _event(pg_db, 4, account, days_ago=2, status="hidden")
    await _event(pg_db, 5, account, days_ago=2, scope_ok=False)
    await _event(pg_db, 6, account, days_ago=2, role="mentioned")
    await _event(pg_db, 7, account, days_ago=2, source="gmail")
    await _event(pg_db, 8, other, days_ago=1)

    assert (await get_entity_context(card))["recent_30d_messages"] == 0
    assert (await get_entity_context(account))["recent_30d_messages"] == 2

    await merge_entities(card, [account], "synthetic")

    listed, _ = await filtered_events(EventFilter(
        author_ids=(card,), kind="message", start=utc_naive_now() - timedelta(days=30)))
    assert (await get_entity_context(card))["recent_30d_messages"] == len(listed) == 2
