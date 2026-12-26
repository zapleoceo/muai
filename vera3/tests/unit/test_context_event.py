"""POST /context/event: переписка WhatsApp и цепочка письма, автор, недавнее, дедлайн."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from brain_search.context import event_context as ec
from brain_search.context import event_repo
from brain_search.context.models import EventContextQuery
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph_entities import EntityRow
from vera_shared.db.models_graph_relations import RelationshipRow
from vera_shared.db.models_links import EventEntityRow

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 1, 12, 0, 0)
OWNER, IVAN = 1, 2


@pytest.fixture(autouse=True)
def _no_room_sql(monkeypatch):
    """refs @> jsonb — только Postgres; карточки проверяются на проде."""
    monkeypatch.setattr(event_repo, "open_tasks", AsyncMock(return_value=["t-1"]))
    monkeypatch.setattr(ec, "_owner", AsyncMock(return_value=OWNER))


def event(eid: int, minutes: int, source: str, *, status: str = "done", account: str = "a",
          nature: str | None = None, **meta: Any) -> EventRow:
    return EventRow(id=eid, source=source, source_event_id=str(eid), account=account,
                    nature=nature, content_text=f"Date: x\n---\nmsg {eid}",
                    occurred_at=T0 + timedelta(minutes=minutes),
                    triage_status=status, metadata_=meta)


async def add(*rows: Any) -> None:
    async with get_session() as s:
        s.add_all(rows)
        await s.commit()


async def ctx(event_id: int, before: int = 5, budget_ms: int = 60_000):
    """Срок с запасом: занятая машина CI не должна превращать ответ в неполный."""
    q = EventContextQuery(event_id=event_id, before=before)
    return await ec.event_context(q.model_copy(update={"budget_ms": budget_ms}))


async def test_whatsapp_chat_before_event(sqlite_db):
    wa = {"chat_id": "77@s.whatsapp.net"}
    await add(event(1, -3, "whatsapp", **wa), event(2, -2, "whatsapp", **wa),
              event(3, -1, "whatsapp", chat_id="88@s.whatsapp.net"),
              event(4, 0, "whatsapp", **wa), event(5, 1, "whatsapp", **wa))
    got = await ctx(4, before=1)
    assert [t.event_id for t in got.thread] == [2, 4]
    assert got.open_tasks == ["t-1"] and not got.degraded


async def test_email_returns_its_thread_across_weeks(sqlite_db):
    await add(event(1, -14 * 24 * 60, "gmail", thread_id="th1"),
              event(2, -60, "gmail", thread_id="th2"),
              event(3, 0, "gmail", thread_id="th1"),
              event(4, -100 * 24 * 60, "gmail", thread_id="th1"))
    got = await ctx(3)
    assert [t.event_id for t in got.thread] == [1, 3]


async def test_email_without_thread_is_alone(sqlite_db):
    await add(event(1, -5, "gmail"), event(2, 0, "gmail"))
    assert [t.event_id for t in (await ctx(2)).thread] == [2]


async def test_author_role_and_recent_contact(sqlite_db):
    await add(EntityRow(id=OWNER, type="person", name="Owner"),
              EntityRow(id=IVAN, type="person", name="Ivan"),
              RelationshipRow(subject_entity_id=IVAN, object_entity_id=OWNER,
                              predicate="client_of", confidence=0.9),
              event(1, -600, "telegram", chat_id=5, chat_type="user"),
              event(2, -300, "voice", nature="conversation_with_me"),
              event(3, -200, "gmail", status="hidden"),
              event(4, 0, "whatsapp", chat_id="9"),
              event(5, 60, "telegram", chat_id=5, chat_type="user"),
              event(6, -100, "gmail", account="work"))
    await add(*[EventEntityRow(event_id=e, entity_id=IVAN, role=r, source_of_link="alias")
                for e, r in ((1, "author"), (2, "participant"), (3, "recipient"),
                             (4, "author"), (5, "author"), (6, "author"))])
    got = await ctx(4)
    assert got.author is not None
    assert (got.author.name, got.author.role) == ("Ivan", "client_of")
    assert got.author.last_contact_at == "2026-12-01T07:00:00"
    assert [r.event_id for r in got.related] == [2, 1]


async def test_owner_is_author(sqlite_db):
    await add(EntityRow(id=OWNER, type="person", name="Owner"), event(1, 0, "gmail"))
    await add(EventEntityRow(event_id=1, entity_id=OWNER, role="author", source_of_link="alias"))
    assert (await ctx(1)).author.role == "owner"


async def test_unknown_event(sqlite_db):
    with pytest.raises(ec.EventNotFound):
        await ctx(404)


async def test_hidden_event_is_not_served(sqlite_db):
    await add(event(1, 0, "gmail", status="hidden"))
    with pytest.raises(ec.EventNotFound):
        await ctx(1)


async def test_slow_part_degrades_without_failing(sqlite_db, monkeypatch):
    async def slow(*_a: Any) -> list[str]:
        await asyncio.sleep(60)
        return ["late"]

    monkeypatch.setattr(event_repo, "open_tasks", slow)
    await add(event(1, 0, "gmail", thread_id="t"))
    got = await ctx(1, budget_ms=1500)
    assert got.degraded and got.open_tasks == []
    assert [t.event_id for t in got.thread] == [1]
