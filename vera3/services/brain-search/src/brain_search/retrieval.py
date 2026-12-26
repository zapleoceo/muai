"""Fetch bounded search candidates from events.

The primary path includes recent events before their embeddings exist. FTS,
project and time scopes use a left join for optional vector similarity; the
unscoped vector path also keeps unembedded recent rows. ANN adds older semantic
matches; it runs concurrently with the primary query, each in its own session
(prod 08.12.2026: the two legs were 1-8 s each, run back to back). Search does
not mutate stored events.

Модули выборки: `retrieval_select` (форма SELECT, `Candidates`, лимиты пула),
`retrieval_primary` (режимы основной выборки и её запасные пути),
`retrieval_exact` (по id и по цитате), `transcripts` (вырезка расшифровки).
"""
from __future__ import annotations

import asyncio
import logging

from vera_shared.db.engine import get_session

from brain_search.ann import merge_candidates
from brain_search.budget import DEFAULT, SearchBudget
from brain_search.identifier_rows import fetch_identifier_rows, merge_identifier_rows
from brain_search.retrieval_exact import _exact_rows, _phrase_rows
from brain_search.retrieval_filters import LinkScope, is_scoped, semantic_filter
from brain_search.retrieval_primary import _primary_within
from brain_search.retrieval_select import Candidates
from brain_search.rows import Candidate
from brain_search.semantic import fetch_semantic
from brain_search.title_rows import fetch_title_rows, merge_title_rows

log = logging.getLogger(__name__)


async def fetch_candidates(
    *, ts_query: str, acc_words: list[str], time_range, project,
    q_vec: list[float] | None, limit: int, source: str | None = None,
    links: LinkScope | None = None,
    exact_event_ids: list[int] | None = None,
    tickets: list[str] | None = None,
    title: str | None = None,
    phrase: str | None = None,
    budget: SearchBudget = DEFAULT,
) -> Candidates:
    """Кандидаты для скоринга: основной режим + смысловые из ANN. Частые слова из `ts_query`
    уже убраны (`frequent_terms`): это делает вызывающий, один раз для всех своих выборок."""
    if exact_event_ids or phrase:
        async with get_session() as s:
            if exact_event_ids:
                rows = await _exact_rows(s, exact_event_ids[:limit], source, links,
                                         time_range=time_range, project=project)
                return Candidates([Candidate.of(row) for row in rows], "exact_id")
            rows = await _phrase_rows(s, phrase, source, links,
                                      time_range=time_range, project=project)
            return Candidates([Candidate.of(row) for row in rows], "phrase")
    found = await _primary_and_semantic(
        budget, q_vec, ts_query=ts_query, acc_words=acc_words, time_range=time_range,
        project=project, limit=limit, source=source, links=links)
    if tickets or (title and time_range):
        async with get_session() as s:
            if tickets:
                exact = await fetch_identifier_rows(
                    s, tickets, source=source, links=links,
                    time_range=time_range, project=project)
                found.rows = merge_identifier_rows(found.rows, exact)
                found.mode += "+ticket"
            if title and time_range:
                exact_titles = await fetch_title_rows(
                    s, title, source=source, links=links,
                    time_range=time_range, project=project)
                found.rows = merge_title_rows(found.rows, exact_titles)
                found.title_found = bool(exact_titles)
                found.mode += "+title"
    found.rows = [Candidate.of(r) for r in found.rows]
    return found


async def _primary_leg(budget: SearchBudget, **kw) -> tuple[Candidates, bool]:
    async with get_session() as s:
        return await _primary_within(s, fts_timeout_ms=budget.fts_timeout_ms, **kw)


async def _primary_and_semantic(budget: SearchBudget, q_vec: list[float] | None,
                                **kw) -> Candidates:
    """Основная выборка и ANN параллельно. Если основная ушла без вектора
    (event_embeddings под блокировкой), смысловые строки отбрасываются —
    как раньше, когда ANN в этом случае не запускался вовсе."""
    if q_vec is None:
        found, _ = await _primary_leg(budget, q_vec=None, **kw)
        return found
    where, params = semantic_filter(kw["project"], kw["time_range"], kw["source"], kw["links"])
    (found, with_vec), semantic = await asyncio.gather(
        _primary_leg(budget, q_vec=q_vec, **kw),
        fetch_semantic(q_vec, where, params, timeout_ms=budget.ann_timeout_ms,
                       scoped_k=budget.ann_scoped_k,
                       scoped=is_scoped(kw["project"], kw["time_range"],
                                        kw["source"], kw["links"])))
    if with_vec:
        before = len(found.rows)
        found.rows = merge_candidates(found.rows, semantic)
        log.info("retrieval=%s+ann: %d → %d", found.mode, before, len(found.rows))
    return found
