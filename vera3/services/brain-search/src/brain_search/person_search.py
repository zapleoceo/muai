"""Кандидаты по человеку из вопроса: события, где он автор, адресат или участник.

Идёт параллельно с основной выборкой (`search_service`), поэтому почти не
добавляет времени. Строки помечаются фокусом: скоринг поднимает их и только к
ним применяет свежесть (`scoring.score_candidates`). Человек не распознан —
фокуса нет, и поиск ведёт себя как раньше. Время — из бюджета основной выборки: занятая
таблица или долгий запрос отменяют только подсказку, а не держат весь поиск.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from vera_shared.db import vectors
from vera_shared.db.engine import get_session

from brain_search.ann import _db_error_name
from brain_search.budget import DEFAULT, SearchBudget
from brain_search.context.deadline import Deadline
from brain_search.person_rows import fetch_person_rows
from brain_search.person_scope import resolve_people
from brain_search.retrieval import Candidates
from brain_search.rows import Candidate

log = logging.getLogger(__name__)


async def person_pool(question: str, *, ts_query: str, q_vec: list[float] | None,
                      project: Any = None,
                      time_range: tuple[datetime, datetime] | None = None,
                      budget: SearchBudget = DEFAULT) -> list[Candidate]:
    """События человека из вопроса; пусто — человека нет или запрос не удался."""
    try:
        async with get_session() as s:
            # без потолка полнотекста (обычный поиск) — предел смыслового шага, такой же добавки
            deadline = Deadline(budget.fts_timeout_ms or vectors.ANN_STATEMENT_TIMEOUT_MS)
            people = await resolve_people(s, question, deadline)
            if not people:
                return []
            await deadline.limit(s)
            return await fetch_person_rows(s, people, ts_query=ts_query, q_vec=q_vec,
                                           project=project, time_range=time_range)
    except (SQLAlchemyError, OSError) as e:
        # Подсказка, а не условие поиска: без неё ответ тот же, что до неё. В журнал — только
        # тип ошибки: в тексте ошибки базы параметры запроса, то есть слова вопроса.
        log.warning("person focus: people lookup failed (%s)",
                    _db_error_name(e) if isinstance(e, DBAPIError) else type(e).__name__)
        return []


def merge_focus(found: Candidates, pool: list[Candidate]) -> frozenset[int]:
    """Пул человека — в начало кандидатов; возвращает id фокуса."""
    if not pool:
        return frozenset()
    focus = {c.id: c for c in pool}
    found.rows = [*focus.values(), *(c for c in found.rows if c.id not in focus)]
    found.mode += "+person"
    return frozenset(focus)
