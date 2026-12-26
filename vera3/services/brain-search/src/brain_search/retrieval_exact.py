"""Точные выборки в обход полнотекста и векторов: события по названным id и
цитата целиком. Фильтры доступа и рамки запроса те же, что у основной выборки.
"""
from __future__ import annotations

from typing import Any

from brain_search.fts import fts_phrase_match_sql
from brain_search.identifier_rows import IDENTIFIER_RANK
from brain_search.retrieval_filters import LinkScope, semantic_filter
from brain_search.retrieval_select import CANDIDATE_POOL, _select
from brain_search.rows import Candidate


async def _exact_rows(s, event_ids: list[int], source: str | None,
                      links: LinkScope | None, *, time_range=None, project=None) -> list[Any]:
    """Read named legacy events independently of FTS and embedding freshness."""
    scope_sql, scope_params = semantic_filter(project, time_range, source, links)
    binds = {f"event_id_{i}": event_id for i, event_id in enumerate(event_ids)}
    placeholders = ",".join(f":event_id_{i}" for i in range(len(event_ids)))
    stmt = _select(
        extra_cols="1000.0 AS rank, account", join="LEFT JOIN",
        where=f"events.id IN ({placeholders}) AND ({scope_sql})",
        order="events.id", limit_sql=str(len(event_ids)),
    )
    rows = list((await s.execute(stmt, binds | scope_params)).all())
    by_id = {Candidate.of(row).id: row for row in rows}
    return [by_id[event_id] for event_id in event_ids if event_id in by_id]


async def _phrase_rows(s, phrase: str, source: str | None,
                       links: LinkScope | None, *, time_range=None, project=None) -> list[Any]:
    """Return contiguous quoted matches within the same access and scope filters."""
    scope_sql, scope_params = semantic_filter(project, time_range, source, links)
    content_match = " OR ".join(
        f"to_tsvector('{cfg}', content_text) @@ phraseto_tsquery('{cfg}', :phrase)"
        for cfg in ("russian", "indonesian")
    )
    # расшифровку в кандидаты не берём: вырезку отдаваемым строкам делает fill_transcripts
    content_expr = f"CASE WHEN ({content_match}) THEN content_text END"
    stmt = _select(
        extra_cols=f"{IDENTIFIER_RANK} AS rank, account", join="LEFT JOIN",
        where=f"({scope_sql}) AND {fts_phrase_match_sql('phrase')}",
        order="occurred_at DESC", limit_sql=str(CANDIDATE_POOL),
        content_expr=content_expr,
    )
    return list((await s.execute(stmt, {**scope_params, "phrase": phrase})).all())
