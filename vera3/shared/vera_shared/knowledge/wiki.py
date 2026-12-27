"""Wiki: темы и факты с источниками. Только чтение: своей копии фактов у неё нет.

Факты берутся из двух мест, где они уже лежат: `knowledge_facts` (слой знаний, только подтверждённые) и
`relationships` (связи людей и организаций с событием-основанием). Непроверенное читает `candidates`. Факт без события-источника не показывается, а считается.
Право читать проверяется по источнику при каждой выдаче, правило общее — `scope.filter_visible`.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.entity_keys import entity_key, entity_of
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES, scope_account
from vera_shared.knowledge.facts import FactStatus
from vera_shared.knowledge.origins import personal_mark
from vera_shared.knowledge.personal_events import explicitly_personal
from vera_shared.knowledge.scope import Origin, Reader, filter_visible
from vera_shared.knowledge.wiki_repo import load_cards, load_facts, load_relations

#: Супергруппа для владельца — та же группа.
_ONE_KIND = {"supergroup": "group"}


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
    version: int = 0
    #: Событие с вопросом, на который это ответ.
    question_id: int | None = None
    question: Origin | None = None

    @property
    def origins(self) -> list[Origin]:
        return [self.origin, *([self.question] if self.question else [])]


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
    board = scope_account(row["question_source"] or "", row["question_account"], row["question_board"])
    question = Origin(row["question_source"], board, None) if row["asked"] else None
    return Statement(key=f"fact:{row['fact_id']}", topic=row["entity_id"], label=row["attribute"],
                     text=row["value"], status=row["status"], unit=row["unit"], version=row["version"],
                     question_id=row["question_id"], question=question, **_source(row))


def _supported(row: Any) -> bool:
    """Источник факта на месте: событие, а у ответа и вопрос. Ставшее явно личным закрывается."""
    if row["event_id"] is None or row["event_status"] in WITHDRAWN_STATUSES:
        return False
    if row["asked"] and (row["question_id"] is None or row["question_status"] in WITHDRAWN_STATUSES):
        return False
    return not (personal_mark(row["project"], row["personal"])
                or personal_mark(row["question_project"], row["question_personal"]))


async def open_facts(s: AsyncSession, reader: Reader, *statuses: FactStatus) -> tuple[list[Statement], int]:
    """Факты в этих состояниях с доступным источником и сколько их всего."""
    rows = await load_facts(s, *statuses)
    named = await explicitly_personal(s, {
        row[name] for row in rows if row["pilot"] for name in ("event_id", "question_id") if row[name] is not None})
    kept = [row for row in rows if _supported(row) and not (row["pilot"] and named & {row["event_id"], row["question_id"]})]
    return await _visible([_fact(row) for row in kept], reader), len(rows)


async def _visible(found: list[Statement], reader: Reader) -> list[Statement]:
    registry = (await load_accounts()).registry((o.source, o.account or "") for st in found for o in st.origins)
    return filter_visible(found, lambda st: st.origins, reader, registry)


async def topic_names(s: AsyncSession, keys: Iterable[str]) -> dict[str, tuple[str, str]]:
    """Ключ темы → (имя, вид). Карточки, которой уже нет, в ответе не будет."""
    wanted = set(keys)
    found = {key: (key.removeprefix("project:"), "project") for key in wanted if key.startswith("project:")}
    ids = {entity for key in wanted if (entity := entity_of(key)) is not None}
    for number, name, kind in await load_cards(s) if ids else ():
        if number in ids:
            found[entity_key(number)] = (name, _ONE_KIND.get(kind, kind))
    return found


async def _statements(s: AsyncSession, reader: Reader) -> tuple[list[Statement], int, int]:
    """→ доступные факты, сколько связей без события и сколько всего фактов с событием."""
    relations = await load_relations(s)
    facts, total = await open_facts(s, reader, FactStatus.CONFIRMED)
    unsourced = sum(row["event_id"] is None for row in relations)
    known = [st for row in relations if row["event_id"] is not None and row["event_status"] not in WITHDRAWN_STATUSES
             for st in _relation(row)]
    return [*await _visible(known, reader), *facts], unsourced, len(relations) + total - unsourced


async def load_wiki(reader: Reader = Reader.OWNER) -> Wiki:
    """Все темы, по которым есть хотя бы один факт с доступным источником; свежие первыми."""
    async with get_session() as s:
        found, unsourced, sourced = await _statements(s, reader)
        names = await topic_names(s, (key for st in found for key in (st.topic, st.other) if key))
    statements = [st for st in found if st.topic in names and (st.other is None or st.other in names)]
    grouped: dict[str, list[Statement]] = {}
    for st in sorted(statements, key=lambda st: (st.occurred_at, st.key), reverse=True):
        grouped.setdefault(st.topic, []).append(st)
    topics = [Topic(key, *names[key], tuple(items)) for key, items in grouped.items()]
    topics.sort(key=lambda t: (-t.updated_at.timestamp(), t.title.casefold()))
    return Wiki(tuple(topics), {key: name for key, (name, _) in names.items()}, unsourced,
                sourced - len({st.key for st in statements}))


def _said(st: Statement, wiki: Wiki) -> str:
    """Слова факта, по которым его ищут. У связи `label` — служебный код роли, в поиск он не идёт."""
    about = wiki.titles.get(st.other, "") if st.other else f"{st.label} {st.unit or ''}"
    return f"{st.text} {about}".casefold()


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
                          if all(w in f"{title} {_said(st, wiki)}" for w in words)), None):
            by_fact.append((topic, hit))
    return by_name + by_fact
