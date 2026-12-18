"""Кандидаты по человеку из вопроса: события, где он автор, адресат или участник.

Идёт параллельно с основной выборкой (`search_service`), поэтому почти не
добавляет времени. Строки помечаются фокусом: скоринг поднимает их и только к
ним применяет свежесть (`scoring.score_candidates`). Человек не распознан —
фокуса нет, и поиск ведёт себя как раньше.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session

from brain_search.person_rows import fetch_person_rows
from brain_search.person_scope import resolve_people
from brain_search.retrieval import Candidates
from brain_search.rows import Candidate

log = logging.getLogger(__name__)


async def person_pool(question: str, *, ts_query: str, q_vec: list[float] | None,
                      project: Any = None,
                      time_range: tuple[datetime, datetime] | None = None) -> list[Candidate]:
    """События человека из вопроса; пусто — человека нет или запрос не удался."""
    try:
        people = await resolve_people(question)
        if not people:
            return []
        async with get_session() as s:
            return await fetch_person_rows(s, people, ts_query=ts_query, q_vec=q_vec,
                                           project=project, time_range=time_range)
    except SQLAlchemyError:
        # Подсказка, а не условие поиска: без неё ответ тот же, что до неё.
        log.warning("person focus: people lookup failed", exc_info=True)
        return []


def merge_focus(found: Candidates, pool: list[Candidate]) -> frozenset[int]:
    """Пул человека — в начало кандидатов; возвращает id фокуса."""
    if not pool:
        return frozenset()
    focus = {c.id: c for c in pool}
    found.rows = [*focus.values(), *(c for c in found.rows if c.id not in focus)]
    found.mode += "+person"
    return frozenset(focus)
