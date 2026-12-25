"""«Wiki»: темы, факты темы и их источники. Собирает `vera_shared.knowledge.wiki`, здесь только подписи и страницы."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import HTTPException, Path, Query
from vera_shared.knowledge.entity_keys import is_topic_key
from vera_shared.knowledge.wiki import Statement, Topic, Wiki, load_wiki, matching
from vera_shared.redact_view import redact_tree

from dashboard.console.vera.gate import section_router
from dashboard.graph_labels import role_label
from dashboard.source_registry import resolve_source

router = section_router()
PAGE = 50
KINDS = {"person": "Люди", "organization": "Организации", "project": "Проекты", "group": "Группы",
         "supergroup": "Группы", "channel": "Каналы", "bot": "Боты"}
KIND_OF_ONE = {"person": "человек", "organization": "организация", "project": "проект", "group": "группа",
               "supergroup": "группа", "channel": "канал", "bot": "бот"}
STATUS = {"proposed": "не проверен", "confirmed": "подтверждён", "disputed": "оспорен"}
_Offset = Annotated[int, Query(ge=0, le=1_000_000)]


def _statement(st: Statement, wiki: Wiki) -> dict[str, Any]:
    label = role_label(st.label, st.direction) if st.direction else st.label
    return {"key": st.key, "label": label[:1].upper() + label[1:],
            "text": " ".join(filter(None, (st.text, st.unit))), "status": STATUS.get(st.status or ""),
            "other": {"key": st.other, "title": wiki.titles[st.other]} if st.other else None,
            "source": {"event_id": st.event_id, "title": resolve_source(st.origin.source).title,
                       "occurred_at": st.occurred_at.isoformat()}}


def _topic(topic: Topic) -> dict[str, Any]:
    return {"key": topic.key, "title": topic.title, "kind": KIND_OF_ONE.get(topic.kind, "тема"),
            "facts": len(topic.statements), "sources": topic.sources, "updated_at": topic.updated_at.isoformat()}


def _kinds(wiki: Wiki) -> list[dict[str, str]]:
    present = {topic.kind for topic in wiki.topics}
    return [{"key": key, "label": label} for key, label in KINDS.items() if key in present]


@router.get("/wiki")
async def vera_wiki(q: Annotated[str, Query(max_length=200)] = "", kind: Annotated[str, Query(max_length=40)] = "",
                    offset: _Offset = 0) -> dict[str, Any]:
    wiki = await load_wiki()
    found = matching(wiki, q, kind)
    page = [{**_topic(topic), "hit": _statement(hit, wiki) if hit else None}
            for topic, hit in found[offset:offset + PAGE]]
    after = offset + PAGE
    return redact_tree({"topics": page, "found": len(found), "total": len(wiki.topics),
                        "next_offset": after if after < len(found) else None, "kinds": _kinds(wiki),
                        "unsourced": wiki.unsourced, "closed": wiki.closed})


@router.get("/wiki/{key}")
async def vera_wiki_topic(key: Annotated[str, Path(max_length=64)], offset: _Offset = 0) -> dict[str, Any]:
    wiki = await load_wiki()
    topic = next((t for t in wiki.topics if t.key == key), None) if is_topic_key(key) else None
    if topic is None:
        raise HTTPException(404, "Темы нет: у неё не осталось фактов с доступным источником")
    after = offset + PAGE
    return redact_tree({**_topic(topic), "next_offset": after if after < len(topic.statements) else None,
                        "items": [_statement(st, wiki) for st in topic.statements[offset:after]]})
