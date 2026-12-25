"""Выдуманные темы Wiki на SQLite: связи графа, факты слоя знаний и события, на которых они стоят."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import EntityRow, RelationshipRow
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.events_view import event_key
from vera_shared.knowledge.queue import digest

NOW = datetime(2026, 12, 20, 9, 0)
_TABLES = (
    "CREATE TABLE IF NOT EXISTS knowledge_events (event_key TEXT PRIMARY KEY, source TEXT, account TEXT,"
    " event_id TEXT, event_row_id INTEGER, revision TEXT, seq INTEGER, retracted BOOLEAN DEFAULT false)",
    "CREATE TABLE IF NOT EXISTS knowledge_facts (fact_id TEXT, version INTEGER, current BOOLEAN, event_key TEXT,"
    " revision TEXT, seq INTEGER, entity_id TEXT, attribute TEXT, value TEXT, unit TEXT, author TEXT,"
    " status TEXT, derived_from TEXT DEFAULT '[]')",
)


async def knowledge_tables() -> None:
    """Таблицы миграции 129 живут вне моделей, поэтому `create_all` их не создаёт."""
    async with get_session() as s:
        for table in _TABLES:
            await s.execute(text(table))


async def add_entity(name: str, kind: str = "person") -> int:
    async with get_session() as s:
        row = EntityRow(type=kind, name=name)
        s.add(row)
        await s.flush()
        return row.id


async def add_event(key: str, body: str = "Текст события", *, source: str = "vera_chat", status: str = "done",
                    account: str | None = "me", days: int = 0) -> int:
    async with get_session() as s:
        row = EventRow(source=source, source_event_id=key, account=account, category="generic", content_text=body,
                       occurred_at=NOW - timedelta(days=days), triage_status=status)
        s.add(row)
        await s.flush()
        return row.id


async def add_relation(subject: int, object_: int, event: int | None, fact: str, *, predicate: str = "coworker_of",
                       current: bool = True) -> None:
    async with get_session() as s:
        s.add(RelationshipRow(subject_entity_id=subject, object_entity_id=object_, predicate=predicate, fact=fact,
                              derived_from_event_id=event, is_current=current))


async def add_fact(topic: str, event: int, value: str, *, key: str, attribute: str = "сумма", unit: str | None = None,
                   status: str = "proposed", revision: str = "r1", event_revision: str = "r1",
                   retracted: bool = False, derived: str = "[]") -> None:
    ident = event_key("vera_chat", "me", key)
    async with get_session() as s:
        await s.execute(text(
            "INSERT OR IGNORE INTO knowledge_events VALUES (:k, 'vera_chat', 'me', :id, :row, :rev, 1, :gone)"),
            {"k": ident, "id": key, "row": event, "rev": event_revision, "gone": retracted})
        await s.execute(text(
            "INSERT INTO knowledge_facts VALUES (:id, 1, true, :k, :rev, 1, :topic, :attribute, :value, :unit, 'Вера',"
            " :status, :derived)"),
            {"id": f"{key}-{attribute}", "k": ident, "rev": revision, "topic": topic, "attribute": attribute,
             "value": value, "unit": unit, "status": status, "derived": derived})


def fact_id(entity: int, event: str) -> str:
    """Тот же номер, что считает `knowledge.facts.Fact`."""
    return digest(entity_key(entity), "срок", "vera_chat", "me", event)[:20]


async def add_facts(*facts: tuple[int, str, str], author: str = "x") -> None:
    """Факты с настоящими номерами: (карточка, событие, derived_from)."""
    await knowledge_tables()
    async with get_session() as s:
        for entity, event, derived in facts:
            key = event_key("vera_chat", "me", event)
            await s.execute(text("INSERT OR IGNORE INTO knowledge_events VALUES"
                                 " (:k, 'vera_chat', 'me', :e, 1, 'r', 1, false)"), {"k": key, "e": event})
            await s.execute(text("INSERT INTO knowledge_facts VALUES (:id, 1, true, :k, 'r', 1, :topic, 'срок', 'v',"
                                 " NULL, :author, 'proposed', :d)"),
                            {"id": fact_id(entity, event), "k": key, "topic": entity_key(entity), "d": derived,
                             "author": author})
