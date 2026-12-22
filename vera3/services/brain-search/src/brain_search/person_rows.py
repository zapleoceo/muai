"""События человека из вопроса — одним запросом по индексу участников.

Прежняя версия гоняла полную выборку (полнотекст + ANN) отдельно на каждую
сущность человека: на проде 2-7 с на сущность у активных людей, вопрос шёл до
11 с. Здесь пул ограничен событиями самого человека: последние `RECENT` плюс
совпавшие по словам среди его последних `SCAN`. Ранг и косинус считаются только
по этому пулу.

Контракт допустимых строк — тот же, что у основной выборки: `semantic_filter`
(проект, окно дат, скрытые и разговоры с Верой) и только связи `scope_ok`. Он
применяется внутри `ids`, до LIMIT: иначе недопустимые свежие события вытесняли бы
допустимые, а фильтр после LIMIT оставлял бы пул пустым.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.vectors import as_pg_vector

from brain_search.ann import vec_sim_column
from brain_search.fts import fts_match_sql, fts_rank_sql
from brain_search.retrieval_filters import semantic_filter
from brain_search.rows import META_COLUMNS, Candidate

RECENT = 120
SCAN = 3000
HITS = 120
ROLES = ("author", "recipient", "participant")


def person_rows_sql(*, with_words: bool, with_vec: bool, allowed: str = "TRUE") -> Any:
    # скобки обязательны: без них LIMIT относится ко всему UNION и вытесняет свежие события
    hits = (f"UNION (SELECT ids.event_id FROM ids JOIN events ON events.id = ids.event_id "
            f"WHERE {fts_match_sql()} ORDER BY ids.event_id DESC LIMIT {HITS})"
            ) if with_words else ""
    rank = fts_rank_sql() if with_words else "0.0"
    sim = vec_sim_column() if with_vec else ""
    join = "LEFT JOIN event_embeddings ee ON ee.event_id = events.id" if with_vec else ""
    return text(f"""
        WITH ids AS (
            SELECT DISTINCT lnk.event_id FROM event_entities lnk
            JOIN events ON events.id = lnk.event_id
            WHERE lnk.entity_id IN :pids AND lnk.role IN :roles AND lnk.scope_ok
              AND {allowed}
            ORDER BY lnk.event_id DESC LIMIT {SCAN}),
        pool AS (
            (SELECT event_id FROM ids ORDER BY event_id DESC LIMIT {RECENT})
            {hits})
        SELECT id, source, source_event_id, occurred_at, content_text, importance,
               NULL AS embedding, {rank} AS rank, account{sim}, {META_COLUMNS}
        FROM events JOIN pool ON pool.event_id = events.id
        {join}
        WHERE {allowed}
    """).bindparams(bindparam("pids", expanding=True), bindparam("roles", expanding=True))


async def fetch_person_rows(s: AsyncSession, person_ids: list[int], *, ts_query: str,
                            q_vec: list[float] | None, project: Any = None,
                            time_range: tuple[datetime, datetime] | None = None,
                            ) -> list[Candidate]:
    allowed, scope = semantic_filter(project, time_range)
    params: dict[str, Any] = {**scope, "pids": person_ids, "roles": list(ROLES)}
    if ts_query:
        params["tsq"] = ts_query
    if q_vec:
        params["q"] = as_pg_vector(q_vec)
    sql = person_rows_sql(with_words=bool(ts_query), with_vec=bool(q_vec), allowed=allowed)
    return [Candidate.of(row) for row in (await s.execute(sql, params)).all()]
