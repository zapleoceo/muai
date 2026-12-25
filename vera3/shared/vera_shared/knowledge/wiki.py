"""Wiki: темы и факты с источниками. Только чтение: своей копии фактов у неё нет.

Факты берутся из двух мест, где они уже лежат: `knowledge_facts` (слой знаний) и `relationships`
(связи людей и организаций с событием-основанием). Факт без события-источника не показывается, а считается.
Право читать проверяется по источнику при каждой выдаче, правило общее — `scope.filter_visible`.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.entity_keys import entity_key, entity_of
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES, scope_account
from vera_shared.knowledge.facts import LIVE
from vera_shared.knowledge.scope import Origin, Reader, filter_visible

_EVENT = ("e.id AS event_id, e.source, e.account, e.metadata->>'board_id' AS board, e.occurred_at, "
          "e.triage_status AS event_status")
_RELATIONS = f"""
SELECT r.id, r.subject_entity_id AS subject, r.object_entity_id AS object, r.predicate, r.fact, {_EVENT}
FROM relationships r LEFT JOIN events e ON e.id = r.derived_from_event_id WHERE r.is_current"""
# Ревизия факта и события должна совпадать: иначе ссылка вела бы к тексту, в котором этого факта уже нет.
# Выводы (`derived_from`) опираются ещё и на чужие источники, поэтому без их проверки не показываются.
_FACTS = f"""
SELECT f.fact_id, f.entity_id, f.attribute, f.value, f.unit, f.status, {_EVENT}
FROM knowledge_facts f JOIN knowledge_events k ON k.event_key = f.event_key
LEFT JOIN events e ON e.id = k.event_row_id AND NOT k.retracted AND k.revision = f.revision
WHERE f.current AND f.status IN :live AND CAST(f.derived_from AS text) = '[]'"""


@dataclass(frozen=True)
class Statement:
    """Один факт на странице темы. У связи есть вторая сторона (`other`) и направление, у факта — статус."""
    key: str
    topic: str
    label: str
    text: str = field(repr=False)
    event_id: int
    origin: Origin
    occurred_at: datetime
    status: str | None = None
    unit: str | None = None
    other: str | None = None
    direction: str | None = None


@dataclass(frozen=True)
class Topic:
    key: str
    title: str
    kind: str
    statements: tuple[Statement, ...] = field(repr=False)

    @property
    def updated_at(self) -> datetime:
        return max(s.occurred_at for s in self.statements)

    @property
    def sources(self) -> int:
        return len({s.event_id for s in self.statements})


@dataclass(frozen=True)
class Wiki:
    """`unsourced` — у факта нет события, `closed` — событие скрыто, изменилось, его источник закрыт
    или карточки, о которой факт, больше нет."""
    topics: tuple[Topic, ...]
    titles: dict[str, str]
    unsourced: int = 0
    closed: int = 0


def _when(value: Any) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _source(row: Any) -> dict[str, Any]:
    account = scope_account(row["source"], row["account"], row["board"])
    # «Личное» закрывает событие от рабочих читателей; у Wiki читатель один — владелец.
    return {"event_id": row["event_id"], "origin": Origin(row["source"], account, None),
            "occurred_at": _when(row["occurred_at"])}


def _relation(row: Any) -> list[Statement]:
    """Связь видна на страницах обеих сторон."""
    ends = (("out", row["subject"], row["object"]), ("in", row["object"], row["subject"]))
    return [Statement(key=f"relation:{row['id']}", topic=entity_key(me), label=row["predicate"],
                      text=(row["fact"] or "").strip(), other=entity_key(other), direction=direction, **_source(row))
            for direction, me, other in ends]


def _fact(row: Any) -> Statement:
    return Statement(key=f"fact:{row['fact_id']}", topic=row["entity_id"], label=row["attribute"],
                     text=row["value"], status=row["status"], unit=row["unit"], **_source(row))


async def _names(s: AsyncSession, keys: Iterable[str]) -> dict[str, tuple[str, str]]:
    """Ключ темы → (имя, вид). Карточки, которой уже нет, в ответе не будет."""
    wanted = set(keys)
    found = {key: (key.removeprefix("project:"), "project") for key in wanted if key.startswith("project:")}
    ids = {entity for key in wanted if (entity := entity_of(key)) is not None}
    for row in await s.execute(text("SELECT id, name, type FROM entities")) if ids else ():
        if row[0] in ids:
            found[entity_key(row[0])] = (row[1], row[2])
    return found


async def _statements(s: AsyncSession, reader: Reader) -> tuple[list[Statement], int, int]:
    """→ доступные факты, сколько связей без события и сколько всего фактов с событием."""
    relations = (await s.execute(text(_RELATIONS))).mappings().all()
    facts = (await s.execute(text(_FACTS).bindparams(bindparam("live", expanding=True)),
                             {"live": sorted(map(str, LIVE))})).mappings().all()
    unsourced = sum(row["event_id"] is None for row in relations)
    known = [row for row in (*relations, *facts)
             if row["event_id"] is not None and row["event_status"] not in WITHDRAWN_STATUSES]
    found = [st for row in known for st in (_relation(row) if "predicate" in row else [_fact(row)])]
    registry = (await load_accounts()).registry((st.origin.source, st.origin.account or "") for st in found)
    visible = filter_visible(found, lambda st: [st.origin], reader, registry)
    return visible, unsourced, len(relations) + len(facts) - unsourced


async def load_wiki(reader: Reader = Reader.OWNER) -> Wiki:
    """Все темы, по которым есть хотя бы один факт с доступным источником; свежие первыми."""
    async with get_session() as s:
        found, unsourced, sourced = await _statements(s, reader)
        names = await _names(s, (key for st in found for key in (st.topic, st.other) if key))
    statements = [st for st in found if st.topic in names and (st.other is None or st.other in names)]
    grouped: dict[str, list[Statement]] = {}
    for st in sorted(statements, key=lambda st: (st.occurred_at, st.key), reverse=True):
        grouped.setdefault(st.topic, []).append(st)
    topics = [Topic(key, *names[key], tuple(items)) for key, items in grouped.items()]
    topics.sort(key=lambda t: (-t.updated_at.timestamp(), t.title.casefold()))
    return Wiki(tuple(topics), {key: name for key, (name, _) in names.items()}, unsourced,
                sourced - len({st.key for st in statements}))


def matching(wiki: Wiki, query: str, kind: str = "") -> list[tuple[Topic, Statement | None]]:
    """Темы по словам запроса: сначала совпавшие именем, потом те, где слова нашлись в факте (он и возвращается)."""
    words = query.casefold().split()
    by_name: list[tuple[Topic, Statement | None]] = []
    by_fact: list[tuple[Topic, Statement | None]] = []
    for topic in wiki.topics:
        if kind and topic.kind != kind:
            continue
        title = topic.title.casefold()
        if all(word in title for word in words):
            by_name.append((topic, None))
        elif hit := next((st for st in topic.statements
                          if all(w in f"{title} {st.text.casefold()} {wiki.titles.get(st.other or '', '').casefold()}"
                                 for w in words)), None):
            by_fact.append((topic, hit))
    return by_name + by_fact
