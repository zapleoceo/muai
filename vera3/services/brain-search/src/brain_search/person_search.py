"""Кандидаты по человеку из вопроса: события, где он автор, адресат или участник.

Они идут в общий пул с меткой «фокус»: скоринг поднимает их и только к ним
применяет свежесть (`scoring.score_candidates`). Человек не распознан — фокуса
нет, и поиск ведёт себя как раньше.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.links.filters import from_dict

from brain_search.person_scope import resolve_people
from brain_search.retrieval import Candidates, LinkScope, fetch_candidates

log = logging.getLogger(__name__)


async def person_focus(question: str, found: Candidates,
                       **fetch: Any) -> tuple[Candidates, frozenset[int]]:
    """(пул с событиями человека, id этих событий). `fetch` — аргументы основной выборки."""
    try:
        people = await resolve_people(question)
    except SQLAlchemyError:
        # Подсказка, а не условие поиска: без неё ответ тот же, что до неё.
        log.warning("person focus: people lookup failed", exc_info=True)
        return found, frozenset()
    if not people:
        return found, frozenset()
    scoped = await asyncio.gather(*(
        fetch_candidates(**fetch, links=LinkScope(from_dict({"participant_ids": [pid]})))
        for pid in people))
    focus_rows = {c.id: c for part in scoped for c in part.rows}
    if not focus_rows:
        return found, frozenset()
    log.debug("person focus: %d people, %d events", len(people), len(focus_rows))
    rest = [c for c in found.rows if c.id not in focus_rows]
    found.rows = [*focus_rows.values(), *rest]
    found.mode += "+person"
    return found, frozenset(focus_rows)
