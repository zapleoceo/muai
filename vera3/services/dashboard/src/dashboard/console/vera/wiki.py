"""«Wiki»: темы, факты темы и их источники. Собирает `vera_shared.knowledge.wiki`, здесь только подписи и страницы."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db.engine import get_session
from vera_shared.knowledge import notes_repo
from vera_shared.knowledge.candidates import (
    FactMoved,
    NoSuchFact,
    decide,
    load_candidates,
)
from vera_shared.knowledge.entity_keys import entity_key, entity_of, is_topic_key
from vera_shared.knowledge.notes import Actor, NoteView, SectionView
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.stats import read_queue_status
from vera_shared.knowledge.wiki import (
    Statement,
    Topic,
    Wiki,
    load_wiki,
    matching,
    topic_names,
)
from vera_shared.redact_view import redact_tree

from dashboard.console.vera.gate import CLIENT, WRITE, owner_entity_id, section_router
from dashboard.graph_labels import role_label
from dashboard.source_registry import resolve_source

router = section_router()
PAGE = 50
KINDS = {"person": "Люди", "organization": "Организации", "project": "Проекты", "group": "Группы",
         "channel": "Каналы", "bot": "Боты"}
KIND_OF_ONE = {"person": "человек", "organization": "организация", "project": "проект", "group": "группа",
               "channel": "канал", "bot": "бот"}
STATUS = {"proposed": "не проверен", "confirmed": "подтверждён", "disputed": "оспорен", "rejected": "отклонён"}
NOTE_KIND = {"fact": "факт", "note": "заметка", "hypothesis": "гипотеза"}
_Offset = Annotated[int, Query(ge=0, le=1_000_000)]
#: Страницы читает владелец с сессией Пульта: он видит и личные разделы. Агентам они закрыты в `notes`.
OWNER = Actor("owner", Reader.OWNER)
OWNER_TOPIC = "owner"


class VerdictBody(BaseModel):
    """`version` — та версия, которую человек видел на экране."""
    model_config = ConfigDict(extra="forbid")
    fact: str = Field(min_length=1, max_length=32)
    version: int = Field(ge=1, le=2**31 - 1)
    confirm: bool


def _statement(st: Statement, titles: dict[str, str]) -> dict[str, Any]:
    label = role_label(st.label, st.direction) if st.direction else st.label
    return {"key": st.key, "label": label[:1].upper() + label[1:],
            "text": " ".join(filter(None, (st.text, st.unit))), "status": STATUS.get(st.status or ""),
            **({"fact": st.key.removeprefix("fact:"), "version": st.version} if st.version else {}),
            "other": {"key": st.other, "title": titles[st.other]} if st.other else None,
            "source": {"event_id": st.event_id, "title": resolve_source(st.origin.source).title,
                       "occurred_at": st.occurred_at.isoformat()}}


def _topic(topic: Topic, sections: int = 0) -> dict[str, Any]:
    return {"key": topic.key, "title": topic.title, "kind": KIND_OF_ONE.get(topic.kind, "тема"),
            "facts": len(topic.statements), "sources": topic.sources, "updated_at": topic.updated_at.isoformat(),
            "sections": sections}


def _only_sections(key: str, title: str, kind: str, sections: int) -> dict[str, Any]:
    """Тема без фактов, у которой есть доступные разделы: её показывает только раздел."""
    return {"key": key, "title": title, "kind": KIND_OF_ONE.get(kind, "тема"), "facts": 0, "sources": 0,
            "updated_at": None, "sections": sections}


def _note(note: NoteView) -> dict[str, Any]:
    source = note.source
    shown = ({"event_id": source["event_id"], "title": resolve_source(str(source["source"])).title,
              "occurred_at": source["occurred_at"].isoformat() if hasattr(source["occurred_at"], "isoformat")
              else source["occurred_at"]} if source["kind"] == "event" else {"label": source["label"]})
    return {"note_id": note.note_id, "kind": NOTE_KIND[note.kind.value], "version": note.version, "text": note.text,
            "updated_at": note.updated_at.isoformat(), "source": shown}


def _section(section: SectionView) -> dict[str, Any]:
    return {"id": section.id, "title": section.title, "personal": section.personal, "closed": section.closed,
            "created_at": section.created_at.isoformat(), "notes": [_note(note) for note in section.notes]}


def _kinds(wiki: Wiki) -> list[dict[str, str]]:
    present = {topic.kind for topic in wiki.topics}
    return [{"key": key, "label": label} for key, label in KINDS.items() if key in present]


@router.get("/wiki")
async def vera_wiki(q: Annotated[str, Query(max_length=200)] = "", kind: Annotated[str, Query(max_length=40)] = "",
                    offset: _Offset = 0) -> dict[str, Any]:
    wiki = await load_wiki()
    async with get_session() as s:
        counts = await notes_repo.section_topics(s, OWNER)
        listed = {topic.key for topic in wiki.topics}
        names = await topic_names(s, [key for key in counts if key not in listed])
    found = matching(wiki, q, kind)
    words = q.casefold().split()
    rows = [{**_topic(topic, counts.get(topic.key, 0)), "hit": _statement(hit, wiki.titles) if hit else None}
            for topic, hit in found]
    rows += [{**_only_sections(key, name, what, counts[key]), "hit": None} for key, (name, what) in names.items()
             if (not kind or kind == what) and all(word in name.casefold() for word in words)]
    after = offset + PAGE
    kinds = _kinds(wiki)
    kinds += [{"key": key, "label": label} for key, label in KINDS.items()
              if key in {what for _, what in names.values()} and key not in {k["key"] for k in kinds}]
    return redact_tree({"topics": rows[offset:after], "found": len(rows), "total": len(wiki.topics) + len(names),
                        "next_offset": after if after < len(rows) else None, "kinds": kinds,
                        "unsourced": wiki.unsourced, "closed": wiki.closed})


@router.get("/wiki-queue-status")
async def vera_wiki_queue_status() -> dict[str, int]:
    return await read_queue_status()


@router.get("/wiki-candidates")
async def vera_wiki_candidates(rejected: bool = False, offset: _Offset = 0) -> dict[str, Any]:
    """Непроверенное отдельно от страниц: в темах, поиске и счётчиках Wiki его нет."""
    found = await load_candidates(rejected)
    after = offset + PAGE
    items = [{**_statement(st, {}), "topic": found.titles[st.topic]} for st in found.items[offset:after]]
    return redact_tree({"items": items, "found": len(found.items), "closed": found.closed,
                        "next_offset": after if after < len(found.items) else None})


@router.post("/wiki-candidates", dependencies=WRITE)
async def vera_wiki_verdict(body: VerdictBody) -> dict[str, Any]:
    try:
        status = await decide(body.fact, body.version, body.confirm, CLIENT)
    except NoSuchFact as error:
        raise HTTPException(404, "Такого кандидата нет") from error
    except FactMoved as error:
        raise HTTPException(409, "О нём уже решили или его источник изменился. Обновите список") from error
    return {"ok": True, "status": STATUS[status]}


@router.get("/wiki/{key}")
async def vera_wiki_topic(key: Annotated[str, Path(max_length=64)], offset: _Offset = 0) -> dict[str, Any]:
    owner_id = await owner_entity_id() if key == OWNER_TOPIC or entity_of(key) is not None else None
    if key == OWNER_TOPIC and owner_id is None:
        return {**_only_sections(key, "Про меня", "person", 0), "next_offset": None,
                "items": [], "sections": [], "owner_page": True}
    owner = key == OWNER_TOPIC or (owner_id is not None and key == entity_key(owner_id))
    if key == OWNER_TOPIC and owner_id is not None:
        key = entity_key(owner_id)
    wiki = await load_wiki()
    topic = next((t for t in wiki.topics if t.key == key), None) if is_topic_key(key) else None
    sections: list[SectionView] = []
    named: dict[str, tuple[str, str]] = {}
    if is_topic_key(key):
        async with get_session() as s:
            sections = await notes_repo.sections_of(s, OWNER, key)
            named = await topic_names(s, [key]) if topic is None and sections else {}
    page = [_section(section) for section in sections]
    if topic is None and (key in named or owner):
        return redact_tree({**_only_sections(key, *named.get(key, ("Про меня", "person")), len(sections)),
                            "next_offset": None, "items": [], "sections": page, **({"owner_page": True} if owner else {})})
    if topic is None:
        raise HTTPException(404, "Темы нет: у неё не осталось фактов с доступным источником")
    after = offset + PAGE
    return redact_tree({**_topic(topic, len(sections)), "next_offset": after if after < len(topic.statements) else None,
                        "items": [_statement(st, wiki.titles) for st in topic.statements[offset:after]],
                        "sections": page if not offset else [], **({"owner_page": True} if owner else {})})
