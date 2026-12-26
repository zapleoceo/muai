"""Смысловые кандидаты: ближайшие к вопросу по вектору во ВСЁМ корпусе.

До этого модуля вектор запроса только переупорядочивал ≤200 строк, уже
отобранных полнотекстом `to_tsvector('russian')`, временем или проектом.
Замер на проде 2026-09-13: 444 тыс. эмбеддингов, и текст, не делящий с
вопросом ни одного слова («сколько стоит аренда» → письмо «invoice for the
villa»), не находился никогда — до косинуса он просто не доезжал.

Здесь кандидаты берутся из ANN-индекса (`vectors.ann_candidates_sql`) с теми
же фильтрами проекта/времени, что у основной выборки, и ОБЪЕДИНЯЮТСЯ с ней:
режимы fts/time/project не теряются, смысловые строки добавляются сверху.
Косинус приходит из БД колонкой `vec_sim`. Длинные
события ищутся ещё и по кускам (vera_shared.db.chunk_vectors, миграция 032).
"""
from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db import vectors
from vera_shared.db.chunk_vectors import chunk_candidates_sql
from vera_shared.db.vectors import VEC_TYPE, as_pg_vector

from brain_search.rows import META_COLUMNS, Candidate

log = logging.getLogger(__name__)

#: Сколько грубых кандидатов берём из индекса по Хэммингу перед точным
#: пересчётом. Замер на случайной выборке прода 2026-09-13 (voyage-4,
#: recall@10 после пересчёта против точного перебора, 60 запросов):
#:   корпус 1 тыс.:   50 → 0.995, 100 → 1.0
#:   корпус 3.7 тыс.: 50 → 0.965, 100 → 0.992, 200 → 1.0
#: Нужный запас растёт с корпусом, а на проде он в 120 раз больше выборки,
#: поэтому берём потолок ef_search pgvector — 1000. Цена — ~1000 чтений
#: строк по 2 КБ на запрос (~100-200 мс холодным), на фоне LLM-синтеза в
#: секунды это ничто. Фактический recall на всём корпусе —
#: `backfill_pgvector.py --recall`.
ANN_OVERSAMPLE = 1000
#: То же при фильтре проекта/окна/источника/людей. Под фильтр проходит малая
#: доля корпуса, и iterative scan добирает LIMIT перебором до
#: `vectors.ANN_MAX_SCAN_TUPLES`; при этом потолке recall@10 на проде у 300
#: тот же, что у 500 и 1000 (замер 06.12.2026), а первый проход графа втрое дешевле.
ANN_OVERSAMPLE_SCOPED = 300
#: Сколько смысловых строк добавляется к основной выборке.
ANN_POOL = 200


def q_cast() -> str:
    return f"CAST(:q AS {VEC_TYPE}({vectors.VEC_DIMS}))"


def vec_sim_column() -> str:
    """Хвост SELECT: косинус считает Postgres и отдаёт колонкой vec_sim."""
    return f", 1 - (ee.embedding_vec <=> {q_cast()}) AS vec_sim"


def ann_rows_sql(where: str, chunks: bool = False) -> Any:
    """Строки той же формы, что у retrieval_select._select: id…importance, embedding,
    rank, account, acc_match — плюс vec_sim.

    Один индекс на запрос: векторы событий или (`chunks`) их кусков (миграция
    032). Раньше оба шли одним UNION ALL и исполнялись друг за другом; теперь
    `semantic.fetch_semantic` пускает их параллельно и сам берёт событию
    лучший косинус. GROUP BY нужен кускам: у них event_id повторяется."""
    inner = (chunk_candidates_sql(dims=vectors.VEC_DIMS, where=where) if chunks
             else vectors.ann_candidates_sql(dims=vectors.VEC_DIMS, where=where,
                                             join_events=True))
    return text(f"""
        WITH ann AS ({inner}),
        best AS (SELECT event_id, MAX(sim) AS sim FROM ann GROUP BY event_id)
        SELECT events.id, events.source, events.source_event_id,
               events.occurred_at, events.content_text, events.importance,
               NULL AS embedding, 0.0 AS rank, events.account,
               FALSE AS acc_match, best.sim AS vec_sim, {META_COLUMNS}
        FROM best JOIN events ON events.id = best.event_id
        ORDER BY best.sim DESC
        LIMIT :ann_top
    """)


def oversample(scoped: bool) -> int:
    return ANN_OVERSAMPLE_SCOPED if scoped else ANN_OVERSAMPLE


def ann_params(q_vec: list[float], ann_k: int = ANN_OVERSAMPLE) -> dict[str, Any]:
    return {"q": as_pg_vector(q_vec), "ann_k": ann_k, "ann_top": ANN_POOL}


def _db_error_name(e: DBAPIError) -> str:
    """Имя исходной ошибки драйвера: адаптер SQLAlchemy сворачивает и
    statement_timeout, и lock_timeout, и нехватку памяти в один
    OperationalError — по нему причину не отличить."""
    cause = e.orig.__cause__ if e.orig is not None else None
    return type(cause or e.orig or e).__name__


async def fetch_ann_rows(session: AsyncSession, q_vec: list[float],
                         where: str, params: dict[str, Any],
                         *, scoped: bool = False, chunks: bool = False,
                         timeout_ms: int | None = None,
                         scoped_k: int | None = None) -> list[Any]:
    """`where` — тот же фильтр, что у основной выборки (без FTS-условия).

    Внутри точки сохранения: смысловой шаг — добавка к основной выборке, и его
    отказ (прежде всего statement_timeout, если индекс снесли без рестарта) не
    должен ронять поиск целиком. Откат к точке сохранения заодно снимает
    транзакционные настройки hnsw/statement_timeout. `timeout_ms` — меньший
    потолок для живых вызовов (`budget.LIVE`), `scoped_k` — их меньший запас
    под фильтр; lock_timeout — потому что шаг
    теперь идёт параллельно основной выборке и не узнает, что та упёрлась в
    блокировку event_embeddings (VACUUM FULL)."""
    ann_k = scoped_k if scoped and scoped_k else oversample(scoped)
    settings = vectors.ann_settings_params(ann_k)
    if timeout_ms is not None:
        settings["timeout"] = str(timeout_ms)
    started = time.monotonic()
    try:
        async with session.begin_nested():
            await session.execute(vectors.ANN_SETTINGS_SQL, settings)
            await session.execute(vectors.LOCK_TIMEOUT_SQL, vectors.lock_timeout_params())
            stmt = ann_rows_sql(where, chunks=chunks)
            return list((await session.execute(
                stmt, {**params, **ann_params(q_vec, ann_k)})).all())
    except DBAPIError as e:
        log.warning("ann: смысловой шаг%s пропущен (%s, %d мс, ann_k=%d) — поиск без него",
                    " по кускам" if chunks else "", _db_error_name(e),
                    (time.monotonic() - started) * 1000, ann_k)
        return []


def merge_candidates(primary: list[Any], semantic: list[Any]) -> list[Any]:
    """Основная выборка первой, смысловые — только новые id. Порядок тут
    ничего не решает (переранжирует scoring), важна полнота без дублей.

    Событие, найденное обоими путями, остаётся строкой основной выборки (там
    ts_rank и acc_match), но берёт лучшее сходство: из ANN оно могло прийти
    через кусок, а основная выборка знает только вектор события целиком."""
    ann_sim = {r[0]: Candidate.of(r).vec_sim for r in semantic}
    merged: list[Any] = []
    for r in primary:
        own = Candidate.of(r).vec_sim
        best = ann_sim.get(r[0])
        if best is not None and (own is None or best > own):
            merged.append(Candidate.of(r)._replace(vec_sim=best))
        else:
            merged.append(r)
    seen = {r[0] for r in primary}
    return merged + [r for r in semantic if r[0] not in seen]
