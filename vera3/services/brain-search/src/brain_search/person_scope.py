"""Человек из вопроса → сущности графа, по чьим событиям искать в первую очередь.

Совпадение строгое: при двух словах-именах («Мария Иванова») нужны оба, одиночное
имя должно быть длиной от пяти букв («Нерозя»). Не нашлось — поиск идёт как раньше.
Владелец не считается: он участник почти всего.
"""
from __future__ import annotations

import re

from sqlalchemy import bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.graph.repo import find_people_by_name_pattern
from vera_shared.links.context import owner_entity_id

from brain_search.person_names import name_tokens, stem_pattern

MAX_PEOPLE = 3
MIN_EVENTS = 3
MIN_SINGLE_NAME_LEN = 5

_ACTIVITY = text("""
    SELECT entity_id, count(*) FROM event_entities
    WHERE entity_id IN :ids AND role IN ('author', 'recipient', 'participant')
    GROUP BY entity_id
""").bindparams(bindparam("ids", expanding=True))


def _needed(tokens: list[str]) -> int:
    return min(len(tokens), 2)


async def resolve_people(question: str) -> list[int]:
    tokens = name_tokens(question)
    if not tokens or (len(tokens) == 1 and len(tokens[0]) < MIN_SINGLE_NAME_LEN):
        return []
    patterns = [re.compile(r"(?<![\w])" + stem_pattern(t), re.IGNORECASE) for t in tokens]
    rx = r"\m(" + "|".join(stem_pattern(t) for t in tokens) + ")"
    owner = await owner_entity_id()
    rows = await find_people_by_name_pattern(rx)
    matched = {eid: sum(1 for p in patterns if p.search(names))
               for eid, names in rows if eid != owner}
    best = [eid for eid, n in matched.items() if n >= _needed(tokens)]
    if not best:
        return []
    async with get_session() as s:
        activity = dict((await s.execute(_ACTIVITY, {"ids": best})).all())
    ranked = sorted((eid for eid in best if activity.get(eid, 0) >= MIN_EVENTS),
                    key=lambda eid: -activity[eid])
    return ranked[:MAX_PEOPLE]
