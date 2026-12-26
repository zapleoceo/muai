"""Общая форма выборки кандидатов: колонки SELECT, лимиты пула и результат.

Все ветки поиска (основная, точная по id, по фразе) строят запрос через
`_select`, чтобы строки имели одну форму (`rows.Candidate`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from brain_search.ann import vec_sim_column
from brain_search.rows import META_COLUMNS

#: Ширина выборки до скоринга. Скоринг переупорядочивает по косинусу и
#: весу источника, поэтому забираем заметно больше, чем отдадим.
CANDIDATE_POOL = 200
#: Ветка «ни слов, ни времени, ни вектора» — показать просто свежее.
RECENT_FALLBACK = 30

_BASE_COLUMNS = ("id, source, source_event_id, occurred_at, "
                 "{content_expr} AS content_text, importance")


@dataclass
class Candidates:
    """Строки + пояснение, какой веткой они получены (для логов и тестов)."""
    rows: list[Any]
    mode: str
    acc_words: list[str] = field(default_factory=list)
    title_found: bool = False


def _select(*, extra_cols: str, join: str, where: str, order: str,
            limit_sql: str, with_vec: bool = False,
            content_expr: str = "content_text", fenced: bool = False) -> Any:
    # первые девять колонок — по позициям (rows.Candidate), остальные по именам;
    # седьмая (embedding) зарезервирована и всегда NULL: вектор не покидает БД
    sim = vec_sim_column() if with_vec else ""
    join_sql = f"{join} event_embeddings ee ON ee.event_id = events.id" if with_vec else ""
    source, where_sql = "events", f"WHERE {where}"
    if fenced:
        # ранг считается только по строкам, прошедшим фильтр (см. `_fenced_rank`)
        source, where_sql = f"(SELECT * FROM events WHERE {where} OFFSET 0) events", ""
    return text(f"""
        SELECT {_BASE_COLUMNS.format(content_expr=content_expr)}, NULL AS embedding,
               {extra_cols}{sim}, {META_COLUMNS}
        FROM {source}
        {join_sql}
        {where_sql}
        ORDER BY {order}
        LIMIT {limit_sql}
    """)
