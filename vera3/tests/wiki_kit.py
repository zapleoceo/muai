"""Выдуманные темы Wiki на SQLite: связи графа, факты слоя знаний и события, на которых они стоят."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import EntityAliasRow, EntityRow, RelationshipRow
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.events_view import event_key
from vera_shared.knowledge.queue import digest

NOW = datetime(2026, 12, 20, 9, 0)
_TABLES = (
    "CREATE TABLE IF NOT EXISTS knowledge_events (event_key TEXT PRIMARY KEY, source TEXT, account TEXT,"
    " event_id TEXT, event_row_id INTEGER, revision TEXT, seq INTEGER, retracted BOOLEAN DEFAULT false)",
    "CREATE TABLE IF NOT EXISTS knowledge_facts (fact_id TEXT, version INTEGER, current BOOLEAN, event_key TEXT,"
    " revision TEXT, seq INTEGER, entity_id TEXT, attribute TEXT, value TEXT, unit TEXT, author TEXT,"
    " status TEXT, derived_from TEXT DEFAULT '[]', rule TEXT, run_id INTEGER, question_key TEXT,"
    " question_revision TEXT, verdict TEXT, reviewed_by TEXT, reviewed_at TEXT)",
    # Миграция 152: те же таблицы и те же условия, что в SQL, но в синтаксисе SQLite.
    "CREATE TABLE IF NOT EXISTS wiki_sections (id INTEGER PRIMARY KEY AUTOINCREMENT, topic_key TEXT NOT NULL,"
    " title TEXT NOT NULL, title_norm TEXT NOT NULL, personal BOOLEAN NOT NULL, entity_id INTEGER,"
    " created_by TEXT NOT NULL, created_at TIMESTAMP NOT NULL, CHECK (NOT personal OR entity_id IS NOT NULL))",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_sections_title ON wiki_sections (topic_key, title_norm)",
    "CREATE TABLE IF NOT EXISTS wiki_notes (note_id TEXT PRIMARY KEY, section_id INTEGER NOT NULL"
    " REFERENCES wiki_sections (id), kind TEXT NOT NULL CHECK (kind IN ('fact', 'note', 'hypothesis')),"
    " version INTEGER NOT NULL, status TEXT NOT NULL CHECK (status IN ('active', 'retracted')),"
    " dedupe TEXT NOT NULL, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_notes_live ON wiki_notes (section_id, dedupe) WHERE status = 'active'",
    "CREATE TABLE IF NOT EXISTS wiki_note_versions (note_id TEXT NOT NULL REFERENCES wiki_notes (note_id),"
    " version INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL,"
    " source_kind TEXT NOT NULL CHECK (source_kind IN ('event', 'owner_statement')), source_event_id INTEGER,"
    " source_label TEXT, source_event_fingerprint TEXT, confirmed BOOLEAN NOT NULL CHECK (confirmed),"
    " actor TEXT NOT NULL, reason TEXT,"
    " at TIMESTAMP NOT NULL, PRIMARY KEY (note_id, version), CHECK ((source_kind = 'event' AND source_event_id"
    " IS NOT NULL) OR (source_kind = 'owner_statement' AND source_label IS NOT NULL)))",
    "CREATE TABLE IF NOT EXISTS wiki_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, at TIMESTAMP NOT NULL,"
    " actor TEXT NOT NULL, action TEXT NOT NULL, section_id INTEGER NOT NULL, note_id TEXT, version INTEGER)",
    # Миграция 154.
    "CREATE TABLE IF NOT EXISTS wiki_attachments (section_id INTEGER NOT NULL REFERENCES wiki_sections (id)"
    " ON DELETE CASCADE, asset_id TEXT NOT NULL, revision TEXT NOT NULL, caption TEXT NOT NULL,"
    " purpose TEXT NOT NULL, PRIMARY KEY (section_id, asset_id))",
)

_FACT_COLUMNS = ("fact_id, version, current, event_key, revision, seq, entity_id, attribute, value, unit, author,"
                 " status, derived_from")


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


async def add_owner_person(monkeypatch) -> int:
    telegram_id = "123456789"
    monkeypatch.setenv("OWNER_TELEGRAM_ID", telegram_id)
    entity = await add_entity("Анна Примерова")
    async with get_session() as s:
        s.add(EntityAliasRow(entity_id=entity, source="telegram", identifier=f"user:{telegram_id}"))
    return entity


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
                   retracted: bool = False, derived: str = "[]", question: str | None = None) -> None:
    """`question` — ключ события с вопросом: на его ревизию «r1» и отвечает факт."""
    ident = event_key("vera_chat", "me", key)
    async with get_session() as s:
        await s.execute(text(
            "INSERT OR IGNORE INTO knowledge_events VALUES (:k, 'vera_chat', 'me', :id, :row, :rev, 1, :gone)"),
            {"k": ident, "id": key, "row": event, "rev": event_revision, "gone": retracted})
        await s.execute(text(
            f"INSERT INTO knowledge_facts ({_FACT_COLUMNS}, question_key, question_revision) VALUES"
            " (:id, 1, true, :k, :rev, 1, :topic, :attribute, :value, :unit, 'Вера', :status, :derived, :asked,"
            " CASE WHEN :asked IS NULL THEN NULL ELSE 'r1' END)"),
            {"id": f"{key}-{attribute}", "k": ident, "rev": revision, "topic": topic, "attribute": attribute,
             "value": value, "unit": unit, "status": status, "derived": derived,
             "asked": event_key("vera_chat", "me", question) if question else None})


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
            await s.execute(text(f"INSERT INTO knowledge_facts ({_FACT_COLUMNS}) VALUES (:id, 1, true, :k, 'r', 1, :topic, 'срок', 'v',"
                                 " NULL, :author, 'proposed', :d)"),
                            {"id": fact_id(entity, event), "k": key, "topic": entity_key(entity), "d": derived,
                             "author": author})
