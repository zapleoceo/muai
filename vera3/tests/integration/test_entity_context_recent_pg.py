"""recent_30d_messages на живом Postgres: карточка, в которую влит Telegram-аккаунт,
считает сообщения этого аккаунта. Запрос (`metadata->>'sender_id' = ANY`) на SQLite
не выполняется. Данные синтетические.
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

TG_ID = 900000001
OTHER_TG_ID = 900000002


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


async def _message(get_session, n: int, sender: int, days_ago: int,
                   status: str = "done") -> None:
    from vera_shared.db.models import EventRow

    at = utc_naive_now() - timedelta(days=days_ago)
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id=f"synthetic:{n}",
                       content_text="x", occurred_at=at, received_at=at,
                       triage_status=status, metadata_={"sender_id": str(sender)}))


@pytest.mark.asyncio
async def test_merged_card_counts_the_telegram_account_messages(pg_db):
    from vera_shared.graph import repo
    from vera_shared.graph.dedup import get_entity_context, merge_entities

    card = await repo.upsert_entity(type="person", name="Synthetic Card",
                                    source="gmail", identifier="card@example.test")
    account = await repo.upsert_entity(type="person", name="Synthetic Account",
                                       source="telegram", identifier=f"user:{TG_ID}")
    await _message(pg_db, 1, TG_ID, days_ago=1)
    await _message(pg_db, 2, TG_ID, days_ago=29)
    await _message(pg_db, 3, TG_ID, days_ago=31)
    await _message(pg_db, 4, TG_ID, days_ago=2, status="hidden")
    await _message(pg_db, 5, OTHER_TG_ID, days_ago=1)

    assert (await get_entity_context(card))["recent_30d_messages"] == 0
    assert (await get_entity_context(account))["recent_30d_messages"] == 2

    await merge_entities(card, account)

    merged = await get_entity_context(card)
    assert merged["recent_30d_messages"] == 2
    assert f"user:{TG_ID}" in [a["identifier"] for a in merged["aliases"]]
