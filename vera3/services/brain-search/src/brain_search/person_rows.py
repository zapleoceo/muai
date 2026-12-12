"""События человека из вопроса — одним запросом по индексу участников.

Прежняя версия гоняла полную выборку (полнотекст + ANN) отдельно на каждую
сущность человека: на проде 2-7 с на сущность у активных людей, вопрос шёл до
11 с. Здесь пул ограничен событиями самого человека: последние `RECENT` плюс
совпавшие по словам среди его последних `SCAN`. Ранг и косинус считаются только
по этому пулу.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.vectors import as_pg_vector

from brain_search.ann import vec_sim_column
from brain_search.fts import fts_match_sql, fts_rank_sql
from brain_search.retrieval_filters import NOT_A_WORLD_EVENT
from brain_search.rows import META_COLUMNS, Candidate

RECENT = 120
SCAN = 3000
HITS = 120
ROLES = ("author", "recipient", "participant")


def person_rows_sql(*, with_words: bool, with_vec: bool) -> Any:
    hits = (f"UNION SELECT ids.event_id FROM ids JOIN events ON events.id = ids.event_id "
            f"WHERE {fts_match_sql()} LIMIT {HITS}") if with_words else ""
    rank = fts_rank_sql() if with_words else "0.0"
    sim = vec_sim_column() if with_vec else ""
    join = "LEFT JOIN event_embeddings ee ON ee.event_id = events.id" if with_vec else ""
    return text(f"""
        WITH ids AS (
            SELECT DISTINCT event_id FROM event_entities
            WHERE entity_id IN :pids AND role IN :roles
            ORDER BY event_id DESC LIMIT {SCAN}),
        pool AS (
            (SELECT event_id FROM ids ORDER BY event_id DESC LIMIT {RECENT})
            {hits})
        SELECT id, source, source_event_id, occurred_at, content_text, importance,
               NULL AS embedding, {rank} AS rank, account{sim}, {META_COLUMNS}
        FROM events JOIN pool ON pool.event_id = events.id
        {join}
        WHERE TRUE{NOT_A_WORLD_EVENT}
    """).bindparams(bindparam("pids", expanding=True), bindparam("roles", expanding=True))


async def fetch_person_rows(s: AsyncSession, person_ids: list[int], *, ts_query: str,
                            q_vec: list[float] | None) -> list[Candidate]:
    params: dict[str, Any] = {"pids": person_ids, "roles": list(ROLES)}
    if ts_query:
        params["tsq"] = ts_query
    if q_vec:
        params["q"] = as_pg_vector(q_vec)
    sql = person_rows_sql(with_words=bool(ts_query), with_vec=bool(q_vec))
    return [Candidate.of(row) for row in (await s.execute(sql, params)).all()]
