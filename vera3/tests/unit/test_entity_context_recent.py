"""recent_30d_messages: счёт по индексу связей тем же отбором, что recent_events.
Данные синтетические."""
from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now


@pytest_asyncio.fixture
async def db(tmp_path):
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import (  # noqa: F401
        models,
        models_graph,
        models_links,
        models_pair_roles,
    )
    from vera_shared.db.engine import Base, init_engine

    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None
    engine = await init_engine(f"sqlite+aiosqlite:///{tmp_path / 'ctx.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()
    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None


async def _person(name: str, source: str, identifier: str) -> int:
    from vera_shared.graph import repo
    return await repo.upsert_entity(type="person", name=name, source=source,
                                    identifier=identifier)


async def _event(entity_id: int, *, days_ago: int = 1, source: str = "telegram",
                 status: str = "done", role: str = "author", scope_ok: bool = True) -> int:
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_links import EventEntityRow

    at = utc_naive_now() - timedelta(days=days_ago)
    async with get_session() as s:
        event = EventRow(source=source, source_event_id=f"synthetic:{at.timestamp()}:{role}",
                         content_text="x", occurred_at=at, received_at=at,
                         triage_status=status)
        s.add(event)
        await s.flush()
        s.add(EventEntityRow(event_id=event.id, entity_id=entity_id, role=role,
                             source_of_link="alias", scope_ok=scope_ok))
        return event.id


async def _recent(entity_id: int) -> int:
    from vera_shared.graph.dedup import get_entity_context
    return (await get_entity_context(entity_id))["recent_30d_messages"]


@pytest.mark.asyncio
async def test_counts_messages_the_person_wrote_in_the_last_30_days(db):
    person = await _person("Synthetic", "telegram", "user:900000001")
    await _event(person, days_ago=1)
    await _event(person, days_ago=29, source="slack")
    await _event(person, days_ago=31)

    assert await _recent(person) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invisible", [
    {"status": "hidden"},
    {"scope_ok": False},
    {"role": "mentioned"},
    {"role": "recipient"},
    {"source": "gmail"},
    {"source": "voice"},
    {"source": "claude_chat"},
])
async def test_events_the_caller_cannot_list_are_not_counted(db, invisible):
    person = await _person("Synthetic", "telegram", "user:900000001")
    await _event(person)
    await _event(person, days_ago=2, **invisible)

    assert await _recent(person) == 1


@pytest.mark.asyncio
async def test_another_persons_messages_are_not_counted(db):
    person = await _person("Synthetic", "telegram", "user:900000001")
    other = await _person("Other", "telegram", "user:900000002")
    await _event(other)

    assert await _recent(person) == 0


@pytest.mark.asyncio
async def test_count_equals_what_recent_events_lists_for_the_author(db):
    from vera_shared.links.filters import EventFilter
    from vera_shared.links.read import filtered_events

    person = await _person("Synthetic", "telegram", "user:900000001")
    await _event(person)
    await _event(person, days_ago=3, source="slack")
    await _event(person, days_ago=2, status="hidden")
    await _event(person, days_ago=4, scope_ok=False)
    await _event(person, days_ago=5, source="gmail")

    listed, _ = await filtered_events(EventFilter(
        author_ids=(person,), kind="message", start=utc_naive_now() - timedelta(days=30)))
    assert await _recent(person) == len(listed) == 2


@pytest.mark.asyncio
async def test_merged_card_counts_the_account_messages(db):
    from vera_shared.graph.merge import merge_entities

    card = await _person("Synthetic Card", "gmail", "card@example.test")
    account = await _person("Synthetic Account", "telegram", "user:900000001")
    await _event(account)
    await _event(account, days_ago=2, status="hidden")

    assert await _recent(card) == 0
    await merge_entities(card, [account], "synthetic")

    assert await _recent(card) == 1
