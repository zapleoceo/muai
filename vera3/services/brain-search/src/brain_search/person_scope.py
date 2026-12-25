"""Человек из вопроса → сущности графа, по чьим событиям искать в первую очередь.

Совпадение строгое: при двух словах-именах («Мария Иванова») нужны оба, одиночное
имя должно быть длиной от пяти букв («Бурозя»). Подошли разные люди — выбрать нельзя,
и поиск идёт как раньше, как и когда никто не нашёлся. Владелец не считается: он
участник почти всего.

Один человек в нескольких сущностях (Telegram и рабочая почта) различается так же, как
в поиске дублей графа (`dupe_detect`): имена сходятся до транслита и уменьшительных, у
каждой сущности не свой аккаунт Telegram, владелец не помечал пару разными людьми.
"""
from __future__ import annotations

import os
import re

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db import vectors
from vera_shared.graph.dupe_keys import name_words
from vera_shared.graph.repo import PersonNamesRow, find_people_by_name_pattern
from vera_shared.graph.suggestions import rejected_pairs
from vera_shared.links.name_forms import name_group

from brain_search.context.deadline import Deadline
from brain_search.person_names import name_pattern, name_tokens

MAX_PEOPLE = 3
MIN_EVENTS = 3
MIN_SINGLE_NAME_LEN = 5

_ACTIVITY = text("""
    SELECT entity_id, count(*) FROM event_entities
    WHERE entity_id IN :ids AND role IN ('author', 'recipient', 'participant')
    GROUP BY entity_id
""").bindparams(bindparam("ids", expanding=True))


def _is_owner(person: PersonNamesRow) -> bool:
    return f"user:{os.environ.get('OWNER_TELEGRAM_ID', '')}" in person.telegram_ids


def _name_keys(person: PersonNamesRow) -> list[frozenset[object]]:
    """Слова каждого полного имени. Одиночное («Дмитрий») — слишком слабая улика: оно
    входит в имя любого Дмитрия (так же решает `dupe_keys.name_key`)."""
    keys = [frozenset(w if (g := name_group(w)) is None else g for w in name_words(name))
            for name in person.names]
    return [k for k in keys if len(k) > 1]


def same_person(a: PersonNamesRow, b: PersonNamesRow,
                rejected: set[tuple[int, int]]) -> bool:
    """Две сущности — один человек (правила в заголовке модуля)."""
    if a.entity_id == b.entity_id:
        return True
    if (min(a.entity_id, b.entity_id), max(a.entity_id, b.entity_id)) in rejected:
        return False
    if a.telegram_ids and b.telegram_ids:
        return False
    return any(x <= y or y <= x for x in _name_keys(a) for y in _name_keys(b))


def unambiguous(people: list[PersonNamesRow], hits: dict[int, frozenset[int]],
                rejected: set[tuple[int, int]]) -> list[PersonNamesRow]:
    """Люди, на которых слова вопроса указывают однозначно. `hits` — какие слова совпали:
    полное совпадение важнее частичного, а разные люди на одном слове отменяют друг друга."""
    best = [p for p in people
            if not any(hits[p.entity_id] < hits[q.entity_id] for q in people)]
    disputed: set[int] = set()
    for p in best:
        for q in best:
            shared = hits[p.entity_id] & hits[q.entity_id]
            if shared and not same_person(p, q, rejected):
                disputed |= shared
    return [p for p in best if not hits[p.entity_id] & disputed]


async def resolve_people(s: AsyncSession, question: str, deadline: Deadline) -> list[int]:
    tokens = name_tokens(question)
    if not tokens or (len(tokens) == 1 and len(tokens[0]) < MIN_SINGLE_NAME_LEN):
        return []
    needed = min(len(tokens), 2)
    bodies = [name_pattern(t) for t in tokens]
    patterns = [re.compile(rf"(?<![^\W\d_]){b}(?![^\W\d_])", re.IGNORECASE) for b in bodies]
    await deadline.limit(s)
    await s.execute(vectors.LOCK_TIMEOUT_SQL, vectors.lock_timeout_params())
    found = await find_people_by_name_pattern(
        s, [f"(?<![[:alpha:]]){b}(?![[:alpha:]])" for b in bodies], needed)
    hits = {p.entity_id: frozenset(
        i for i, rx in enumerate(patterns)
        if any(rx.search(n) for n in (*p.names, p.username or ""))) for p in found}
    named = [p for p in found if len(hits[p.entity_id]) >= needed and not _is_owner(p)]
    if not named:
        return []
    ids = [p.entity_id for p in named]
    await deadline.limit(s)
    activity: dict[int, int] = dict((await s.execute(_ACTIVITY, {"ids": ids})).tuples().all())
    active = [p for p in named if activity.get(p.entity_id, 0) >= MIN_EVENTS]
    if len(active) > 1:
        await deadline.limit(s)
        active = unambiguous(active, hits, await rejected_pairs(s, ids))
    ranked = sorted((p.entity_id for p in active), key=lambda eid: -activity[eid])
    return ranked[:MAX_PEOPLE]
