"""Основная выборка кандидатов: режимы `project`/`fts`/`time`/`vector`/`recent`
и её запасные пути — без полнотекста по таймауту бюджета, без вектора, пока
event_embeddings под блокировкой.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.exc import DBAPIError
from vera_shared.db import vectors
from vera_shared.db.vectors import as_pg_vector

from brain_search.accounts import fetch_matching_accounts
from brain_search.budget import STATEMENT_TIMEOUT_SQL, is_canceled
from brain_search.fts import fts_match_sql, fts_rank_sql
from brain_search.retrieval_filters import (
    NOT_A_WORLD_EVENT,
    LinkScope,
    account_clause,
    links_clause,
    project_clause,
    source_clause,
)
from brain_search.retrieval_select import (
    CANDIDATE_POOL,
    RECENT_FALLBACK,
    Candidates,
    _select,
)

# имя журнала прежнее: записи основной выборки не меняются после разделения retrieval.py
log = logging.getLogger("brain_search.retrieval")

_PLAIN = "0.0 AS rank, account"


async def _primary_within(s, *, fts_timeout_ms: int | None = None,
                          **kw) -> tuple[Candidates, bool]:
    """Полнотекст под потолком бюджета; не уложился — та же выборка без слов."""
    if not (fts_timeout_ms and kw["ts_query"]):
        return await _primary_with_degrade(s, **kw)
    try:
        async with s.begin_nested():
            await s.execute(STATEMENT_TIMEOUT_SQL, {"timeout": str(fts_timeout_ms)})
            return await _primary_with_degrade(s, **kw)
    except DBAPIError as e:
        if not is_canceled(e):
            raise
        log.warning("retrieval: полнотекст не уложился в %d мс — выборка без слов",
                    fts_timeout_ms)
    return await _primary_with_degrade(s, **{**kw, "ts_query": ""})


async def _primary_with_degrade(s, **kw) -> tuple[Candidates, bool]:
    """(кандидаты, считался ли косинус в БД). Пока event_embeddings держит
    ACCESS EXCLUSIVE (VACUUM FULL из runbook), JOIN по ней ждёт блокировку;
    lock_timeout обрывает ожидание, и поиск идёт без вектора — на одном
    полнотексте, а не висит минутами."""
    if kw["q_vec"] is None:
        return await _primary(s, with_vec=False, **kw), False
    try:
        async with s.begin_nested():
            await s.execute(vectors.LOCK_TIMEOUT_SQL, vectors.lock_timeout_params())
            return await _primary(s, with_vec=True, **kw), True
    except DBAPIError as e:
        if is_canceled(e):
            raise
        log.warning("retrieval: event_embeddings недоступна (%s) — поиск без вектора",
                    type(e.orig).__name__ if e.orig is not None else type(e).__name__)
    return await _primary(s, with_vec=False, **kw), False


def _fenced_rank(link_sql: str) -> bool:
    """Огородить ли ранг полнотекста за фильтром людей. ts_rank пересчитывает
    to_tsvector на каждом совпадении — это и есть цена полнотекста (прод
    08.12.2026: «жил:*» — 22 тыс. строк, матч 0.2 с, ранг 1.8 с). Планировщик
    считал ранг до EXISTS и сортировал все совпадения; с оградой (OFFSET 0) под
    author_ids=[18] ранжируется 1.3 тыс. из 22 тыс., 2.7 → 0.4 с, выдача та же.
    Без фильтра людей ограда вредна: терялся параллельный план, 2 → 10 с."""
    return bool(link_sql)


async def _run(s, stmt, params: dict[str, Any], mode: str,
               acc_words: list[str] | None = None) -> Candidates:
    rows = list((await s.execute(stmt, params)).all())
    log.info("retrieval=%s: %d", mode, len(rows))
    return Candidates(rows, mode, acc_words or [])


async def _project_rows(s, *, ts_query: str, project, time_range, source,
                        vec_params: dict[str, Any], with_vec: bool,
                        limit: int, links: LinkScope | None = None) -> Candidates:
    """Слова запроса работают внутри проекта: FTS-ранг и ANN-добавка. Только
    когда содержательных слов нет (или они ничего не нашли) — свежее."""
    where, params = project_clause(project, time_range, source, links)
    if ts_query:
        stmt = _select(extra_cols=f"{fts_rank_sql()} AS rank, account",
                       join="LEFT JOIN", where=f"{where} AND {fts_match_sql()}",
                       order="rank DESC, occurred_at DESC",
                       limit_sql=str(CANDIDATE_POOL), with_vec=with_vec,
                       fenced=_fenced_rank(links_clause(links)[0]))
        found = await _run(s, stmt, {**params, **vec_params, "tsq": ts_query},
                           f"project({project.name})+fts")
        if found.rows:
            return found
    stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=where,
                   order="occurred_at DESC", limit_sql=":lim", with_vec=with_vec)
    return await _run(s, stmt, {**params, **vec_params, "lim": max(limit, RECENT_FALLBACK)},
                      f"project({project.name})+recent")


async def _primary(s, *, ts_query: str, acc_words: list[str], time_range,
                   project, q_vec: list[float] | None, with_vec: bool,
                   limit: int, source: str | None = None,
                   links: LinkScope | None = None) -> Candidates:
    """Режимы перечислены в порядке убывания точности."""
    vec_params: dict[str, Any] = {}
    if with_vec and q_vec is not None:
        vec_params = {"q": as_pg_vector(q_vec)}
    time_where = ""
    time_params: dict[str, Any] = {}
    if time_range:
        time_where = " AND occurred_at >= :t_start AND occurred_at < :t_end"
        time_params = {"t_start": time_range[0], "t_end": time_range[1]}
    src_sql, src_params = source_clause(source)
    link_sql, link_params = links_clause(links)
    src_sql, src_params = src_sql + link_sql, {**src_params, **link_params}
    world = NOT_A_WORLD_EVENT + src_sql

    if project is not None:
        return await _project_rows(s, ts_query=ts_query, project=project,
                                   time_range=time_range, source=source,
                                   vec_params=vec_params, with_vec=with_vec,
                                   limit=limit, links=links)

    if ts_query:
        acc_where, acc_match, acc_params = account_clause(
            await fetch_matching_accounts(s, acc_words))
        stmt = _select(
            extra_cols=f"{fts_rank_sql()} AS rank, account, {acc_match} AS acc_match",
            join="LEFT JOIN",
            where=f"({fts_match_sql()}{acc_where}){time_where}{world}",
            # acc_match первым: иначе account-совпадения с rank=0 (англ.
            # письма) отрезаются лимитом в пользу FTS-матчей.
            order="acc_match DESC, rank DESC, occurred_at DESC",
            limit_sql=str(CANDIDATE_POOL), with_vec=with_vec,
            fenced=_fenced_rank(link_sql),
        )
        found = await _run(s, stmt, {"tsq": ts_query, **acc_params, **time_params,
                                     **src_params, **vec_params}, "fts", acc_words)
        if found.rows or not time_range:
            return found
        # FTS ничего не дал, но окно задано — отдадим всё окно

    if time_range:
        stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN",
                       where=f"1=1{time_where}{world}", order="occurred_at DESC",
                       limit_sql=str(CANDIDATE_POOL), with_vec=with_vec)
        return await _run(s, stmt, {**time_params, **src_params, **vec_params}, "time")

    if q_vec is not None:
        # Newly received events can be searched before embedding finishes.
        # Keep them in the recent pool; ANN still adds older semantic matches.
        stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=f"1=1{world}",
                       order="occurred_at DESC", limit_sql=str(CANDIDATE_POOL),
                       with_vec=with_vec)
        return await _run(s, stmt, {**src_params, **vec_params}, "vector+recent")

    stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=f"1=1{world}",
                   order="occurred_at DESC", limit_sql=str(RECENT_FALLBACK))
    return await _run(s, stmt, src_params, "recent")
