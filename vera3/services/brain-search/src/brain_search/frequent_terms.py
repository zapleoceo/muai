"""Слова запроса, совпадающие с заметной долей корпуса, не идут в полнотекст.

Цена полнотекста — `ts_rank`: он пересчитывает to_tsvector на КАЖДОМ
совпадении, и время растёт с суммарным объёмом текста совпавших строк.
Прод 12.12.2026, «Что такое Wizardium?»: русский стеммер режет «такое» до
`так`, а запрос — префиксный, и `так:*` (так, также, такси, таких…) матчит
39 тыс. событий (37 млн символов выжимок, 12 млн стенограмм); вместе с
«wizardium» — 55 тыс. строк, ранг 7.0 из 7.8 с. Одно «wizardium:*» — 1.0 с.

Частоту слова даёт оценка планировщика (статистика GIN-индекса
`ix_events_fts_russian`, только план — без исполнения, ~5 мс на слово). Берётся
одна русская выжимка: OR по четырём индексам планировщик складывает без учёта
пересечений («wizardium» в русском и индонезийском — 17 тыс. + 17 тыс.).
"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db import vectors
from vera_shared.db.engine import get_session

from brain_search.budget import DEFAULT, SearchBudget
from brain_search.context.deadline import Deadline

__all__ = ["FREQUENT_TERM_SHARE", "drop_frequent_terms", "informative_terms"]

log = logging.getLogger(__name__)

#: Слово в каждом двадцатом событии почти ничего не различает, а стоит десятки
#: тысяч пересчётов to_tsvector. Прод 12.12.2026 (570 тыс. событий, порог 28 тыс.):
#: «так:*» 34 тыс. — за порогом; «wizardium» 17 тыс., «аренда» 27 тыс.,
#: «стоит» 20 тыс. — остаются.
FREQUENT_TERM_SHARE = 0.05

_TERM_SEP = " | "
_PLAN_SQL = text("EXPLAIN (FORMAT JSON) SELECT 1 FROM events "
                 "WHERE to_tsvector('russian', content_text) @@ to_tsquery('russian', :term)")
_CORPUS_SQL = text("SELECT reltuples FROM pg_class WHERE oid = 'events'::regclass")


def informative_terms(terms: list[str], estimates: list[float],
                      corpus: float) -> list[str]:
    """Слова под порогом частоты; если за порогом все — запрос как был
    (выкинуть нечего, его цену держит бюджет)."""
    if corpus <= 0:
        return terms
    ceiling = corpus * FREQUENT_TERM_SHARE
    kept = [t for t, rows in zip(terms, estimates, strict=True) if rows < ceiling]
    return kept or terms


def _plan_rows(raw: Any) -> float:
    plan = json.loads(raw) if isinstance(raw, str) else raw
    return float(plan[0]["Plan"]["Plan Rows"])


async def _estimates(s: AsyncSession, terms: list[str],
                     budget: SearchBudget) -> tuple[list[float], float]:
    """EXPLAIN ждёт блокировку таблицы, как и сам запрос: без потолка он держал бы поиск."""
    deadline = Deadline(budget.side_step_ms)
    await deadline.limit(s)
    await s.execute(vectors.LOCK_TIMEOUT_SQL, vectors.lock_timeout_params())
    corpus = float((await s.execute(_CORPUS_SQL)).scalar_one())
    rows = []
    for term in terms:
        await deadline.limit(s)
        rows.append(_plan_rows((await s.execute(_PLAN_SQL, {"term": term})).scalar_one()))
    return rows, corpus


async def drop_frequent_terms(ts_query: str, budget: SearchBudget = DEFAULT) -> str:
    """`w1:* | w2:*` без слов, которые есть в ≥5% событий (см. модуль). Не уложились в
    бюджет или база отказала — запрос без изменений."""
    terms = ts_query.split(_TERM_SEP) if ts_query else []
    if len(terms) < 2:
        return ts_query
    try:
        async with get_session() as s:
            if s.bind.dialect.name != "postgresql":
                return ts_query
            estimates, corpus = await _estimates(s, terms, budget)
    except DBAPIError as e:
        log.warning("fts: оценка частоты слов не удалась (%s) — запрос без изменений",
                    type(e.orig or e).__name__)
        return ts_query
    kept = informative_terms(terms, estimates, corpus)
    if len(kept) < len(terms):
        log.info("fts: частые слова вне полнотекста: %d из %d", len(terms) - len(kept),
                 len(terms))
    return _TERM_SEP.join(kept)
