"""Смысловой отбор кандидатов в brain-search (ANN) и скоринг по косинусу из БД.

До ANN вектор запроса только переупорядочивал ≤200 строк, уже найденных
полнотекстом: текст без общих с вопросом слов не находился никогда. Здесь —
всё, что проверяемо без Postgres: форма SQL (выражение в запросе обязано
совпасть с выражением индекса), объединение с основной выборкой, выбор
ветки по наличию колонки/индекса и ранжирование по `vec_sim`.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_search import (
    ann,
    retrieval,
    retrieval_filters,
    retrieval_primary,
    retrieval_select,
)
from brain_search.scoring import row_similarity, score_rows
from sqlalchemy.exc import DBAPIError
from vera_shared.db import vectors


class _Row(tuple):
    """Строка с доступом по позиции и по имени, как sqlalchemy Row."""

    def __new__(cls, values, **named):
        obj = super().__new__(cls, values)
        obj.__dict__.update(named)
        return obj


def _row(eid, emb=None, rank=0.0, account="", source="gmail", **named):
    return _Row((eid, source, f"s{eid}", datetime(2026, 9, 1), "текст", None,
                 emb, rank, account), **named)


# ─── форма SQL ──────────────────────────────────────────────────────────────


def test_query_repeats_the_index_expression_verbatim():
    """Планировщик берёт выражение-индекс, только если запрос повторяет его
    дословно. Разъедутся `::bit(N)` — поиск молча уйдёт в seq scan ~1 ГБ."""
    index_expr = "(binary_quantize(embedding_vec)::bit(1024))"
    assert index_expr in vectors.ann_index_sql(1024)
    assert "bit_hamming_ops" in vectors.ann_index_sql(1024)
    assert "CONCURRENTLY" in vectors.ann_index_sql(1024)

    sql = vectors.ann_candidates_sql(dims=1024, where="x = 1")
    assert "(binary_quantize(ee.embedding_vec)::bit(1024)) <~>" in sql
    assert "binary_quantize(CAST(:q AS halfvec(1024)))::bit(1024)" in sql
    assert "LIMIT :ann_k" in sql and "LIMIT :ann_top" in sql
    # точный пересчёт косинусом по halfvec после грубого шага
    assert "ORDER BY c.embedding_vec <=> CAST(:q AS halfvec(1024))" in sql
    assert "(x = 1)" in sql and "JOIN events" not in sql


def test_filters_on_events_need_the_join():
    sql = vectors.ann_candidates_sql(dims=3, where="source <> 'x'", join_events=True)
    assert "JOIN events ON events.id = ee.event_id" in sql


@pytest.mark.parametrize(("ann_k", "ef"), [(1000, "1000"), (5000, "1000"), (10, "40")])
def test_ef_search_never_below_limit_and_within_pgvector_bounds(ann_k, ef):
    """ef_search < LIMIT — HNSW молча отдаёт ef_search строк вместо LIMIT."""
    assert vectors.ann_settings_params(ann_k)["ef"] == ef


def test_ann_query_has_a_transaction_scoped_timeout():
    """Снесённый индекс без рестарта превращал бы поиск в минутный seq scan по
    всему корпусу — у смыслового запроса свой потолок, и только на транзакцию,
    чтобы не утечь в пул соединений."""
    sql = str(vectors.ANN_SETTINGS_SQL)
    assert "set_config('statement_timeout', :timeout, true)" in sql
    assert vectors.ann_settings_params(1000)["timeout"] == str(vectors.ANN_STATEMENT_TIMEOUT_MS)
    assert 0 < vectors.ANN_STATEMENT_TIMEOUT_MS <= 10_000


def test_similarity_column_goes_last_so_positions_hold():
    """scoring читает rank и account по позициям 7 и 8 — вставка vec_sim
    в середину сдвинула бы их, и ts_rank стал бы косинусом."""
    sql = str(retrieval_select._select(extra_cols="0.0 AS rank, account", join="JOIN",
                                       where="TRUE", order="id", limit_sql="5",
                                       with_vec=True))
    select_list = sql.split("FROM events")[0]
    assert select_list.index("AS embedding") < select_list.index("AS rank")
    assert select_list.index("AS vec_sim") < select_list.index("AS is_bot")
    plain = str(retrieval_select._select(extra_cols="0.0 AS rank", join="JOIN",
                                         where="TRUE", order="id", limit_sql="5"))
    assert "vec_sim" not in plain and "NULL AS embedding" in plain


def test_ann_rows_have_the_primary_shape():
    sql = str(ann.ann_rows_sql("TRUE"))
    cols = sql.split("FROM best JOIN")[0].split("SELECT events.id")[1]
    for name in ("NULL AS embedding", "0.0 AS rank", "events.account", "AS vec_sim"):
        assert name in cols


def test_semantic_filter_keeps_project_and_window_but_not_text():
    project = SimpleNamespace(name="itstep")
    rng = (datetime(2026, 9, 1), datetime(2026, 9, 2))

    where, params = retrieval_filters.semantic_filter(project, rng)
    assert "project = :pname" in where and params["t_start"] == rng[0]

    where, params = retrieval_filters.semantic_filter(None, rng)
    assert "occurred_at >= :t_start" in where and "vera_chat" in where
    assert "to_tsquery" not in where

    where, params = retrieval_filters.semantic_filter(None, None)
    assert where.startswith("TRUE") and "conversation_with_me" in where
    assert params == {}


# ─── объединение и выбор ветки ──────────────────────────────────────────────


def test_merge_keeps_primary_and_adds_only_new_ids():
    primary = [_row(1, vec_sim=0.5), _row(2, vec_sim=0.95)]
    semantic = [_row(2, vec_sim=0.9), _row(3, vec_sim=0.8)]
    merged = ann.merge_candidates(primary, semantic)
    assert [r[0] for r in merged] == [1, 2, 3]
    assert merged[1] is primary[1]


def test_merge_lifts_similarity_found_through_a_chunk():
    """Длинное письмо нашлось полнотекстом с косинусом всего письма 0.3, а ANN
    нашёл его же через кусок с 0.85 — событие одно, сходство лучшее, а
    ts_rank/account основной выборки на своих позициях."""
    primary = [_row(1, rank=0.7, account="a@x", vec_sim=0.3)]
    merged = ann.merge_candidates(primary, [_row(1, vec_sim=0.85)])
    assert len(merged) == 1
    assert merged[0].vec_sim == 0.85
    assert merged[0][7] == 0.7 and merged[0][8] == "a@x"
    assert row_similarity(merged[0], [1.0]) == 0.85


def test_ann_sql_reads_one_index_and_keeps_one_row_per_event():
    """Векторы событий и куски — разные запросы: `semantic` пускает их параллельно."""
    plain = str(ann.ann_rows_sql("TRUE"))
    assert "event_chunk_embeddings" not in plain and "UNION ALL" not in plain
    sql = str(ann.ann_rows_sql("source <> 'x'", chunks=True))
    assert "FROM event_chunk_embeddings ee" in sql and "FROM event_embeddings ee" not in sql
    assert "MAX(sim)" in sql and "GROUP BY event_id" in sql
    # кусок ищется тем же выражением, что в его индексе
    assert "(binary_quantize(ee.embedding_vec)::bit(1024)) <~>" in sql
    assert sql.rstrip().endswith("LIMIT :ann_top")


class LockNotAvailable(Exception):
    """Подставка asyncpg.LockNotAvailableError."""


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def begin_nested(self):
        return _Savepoint()

    async def execute(self, *_a, **_kw):
        return None


class _Ctx:
    async def __aenter__(self):
        return _Session()

    async def __aexit__(self, *exc):
        return False


def _patch_fetch(monkeypatch, *, semantic, primary_fails: bool = False):
    primary = retrieval_select.Candidates([_row(1)], "fts", ["itstep"])
    modes: list[bool] = []

    async def _primary(_s, *, with_vec, **_kw):
        modes.append(with_vec)
        if with_vec and primary_fails:
            raise DBAPIError("SELECT", {}, LockNotAvailable())
        return primary

    monkeypatch.setattr(retrieval, "get_session", lambda: _Ctx())
    monkeypatch.setattr(retrieval_primary, "_primary", _primary)
    fetch = AsyncMock(return_value=semantic)
    monkeypatch.setattr(retrieval, "fetch_semantic", fetch)
    fetch.modes = modes
    return fetch


@pytest.mark.asyncio
async def test_ann_candidates_are_added_on_top_of_fts(monkeypatch):
    """Главный сценарий: строка без общих слов с вопросом доезжает до скоринга."""
    fetch = _patch_fetch(monkeypatch, semantic=[_row(7, vec_sim=0.8)])
    found = await retrieval.fetch_candidates(
        ts_query="аренда:*", acc_words=["itstep"], time_range=None, project=None,
        q_vec=[0.1, 0.2], limit=15)
    assert [r[0] for r in found.rows] == [1, 7]
    assert found.mode == "fts" and found.acc_words == ["itstep"]
    where, _params = fetch.await_args.args[1], fetch.await_args.args[2]
    assert "to_tsquery" not in where


@pytest.mark.asyncio
async def test_no_ann_without_query_vector(monkeypatch):
    """Брокер эмбеддингов лёг — вектора запроса нет, ANN-запрос не нужен."""
    fetch = _patch_fetch(monkeypatch, semantic=[_row(9)])
    found = await retrieval.fetch_candidates(
        ts_query="x:*", acc_words=[], time_range=None, project=None,
        q_vec=None, limit=15)
    assert [r[0] for r in found.rows] == [1]
    assert fetch.modes == [False]
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_locked_embeddings_table_degrades_to_text_search(monkeypatch):
    """VACUUM FULL держит ACCESS EXCLUSIVE: JOIN по event_embeddings обрывается
    по lock_timeout, поиск идёт без вектора и без ANN, а не виснет. ANN идёт
    параллельно (со своим lock_timeout), его строки отбрасываются."""
    fetch = _patch_fetch(monkeypatch, semantic=[_row(9)], primary_fails=True)
    found = await retrieval.fetch_candidates(
        ts_query="x:*", acc_words=[], time_range=None, project=None,
        q_vec=[0.1], limit=15)
    assert [r[0] for r in found.rows] == [1]
    assert fetch.modes == [True, False]


def test_lock_timeout_is_transaction_scoped_and_short():
    assert "set_config('lock_timeout', :lock_timeout, true)" in str(vectors.LOCK_TIMEOUT_SQL)
    assert 0 < vectors.LOCK_TIMEOUT_MS <= 10_000


def test_primary_select_without_vector_has_no_join_and_null_embedding():
    """Без вектора запроса event_embeddings не трогается вовсе — ни JOIN, ни
    блокировки; позиция embedding зарезервирована и всегда NULL."""
    sql = str(retrieval_select._select(extra_cols="0.0 AS rank", join="LEFT JOIN",
                                       where="TRUE", order="id", limit_sql="5"))
    assert "event_embeddings" not in sql and "NULL AS embedding" in sql


@pytest.mark.asyncio
async def test_unscoped_vector_query_keeps_unembedded_recent_rows(monkeypatch):
    run = AsyncMock(return_value=retrieval_select.Candidates([], "vector+recent"))
    monkeypatch.setattr(retrieval_primary, "_run", run)

    await retrieval_primary._primary(
        _Session(), ts_query="", acc_words=[], time_range=None,
        project=None, q_vec=[0.1, 0.2], with_vec=True, limit=15,
    )

    sql = str(run.await_args.args[1])
    assert "LEFT JOIN event_embeddings ee ON ee.event_id = events.id" in sql
    assert "LIMIT 200" in sql
    assert run.await_args.args[3] == "vector+recent"


# ─── скоринг ────────────────────────────────────────────────────────────────


def test_similarity_comes_from_the_db_column():
    row = _row(1, emb=[0.0, 1.0], vec_sim=0.75)
    assert row_similarity(row, [1.0, 0.0]) == 0.75


def test_row_without_db_similarity_scores_zero():
    assert row_similarity(_row(2), [1.0, 0.0]) == 0.0
    assert row_similarity(_row(2, vec_sim=0.5), None) == 0.0


def test_semantic_only_row_outranks_unrelated_fts_row():
    fts_hit = _row(1, rank=0.05)
    meaning = _row(2, vec_sim=0.8)
    ranked = score_rows([fts_hit, meaning], [0.1], [])
    assert [info["event_id"] for _s, info in ranked] == [2, 1]


# ─── запись и скрипт бэкфила ────────────────────────────────────────────────


def test_embedding_upsert_writes_only_the_vector_column():
    stmt, params = vectors.embedding_upsert(5, [0.5, 0.25])
    sql = str(stmt)
    assert "embedding_vec" in sql and "halfvec" in sql
    assert "jsonb" not in sql.lower() and "embedding," not in sql
    assert params == {"eid": 5, "vec": "[0.5,0.25]"}


def _backfill():
    path = Path(__file__).resolve().parents[2] / "scripts" / "backfill_pgvector.py"
    spec = importlib.util.spec_from_file_location("backfill_pgvector", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_index_build_is_serial_and_memory_capped():
    """Параллельные воркеры строят граф в /dev/shm (256mb) — выключены;
    maintenance_work_mem ограничен, чтобы не упереться в mem_limit postgres."""
    stmts = _backfill().index_build_statements(1024, 192)
    assert stmts[0] == "SET maintenance_work_mem = '192MB'"
    assert stmts[1] == "SET max_parallel_maintenance_workers = 0"
    assert stmts[2] == vectors.ann_index_sql(1024)


def test_recall_at_k():
    recall_at_k = _backfill().recall_at_k
    assert recall_at_k([1, 2, 3, 4], [4, 3, 9, 8]) == 0.5
    assert recall_at_k([], [1]) == 1.0


class _NestedSession:
    """Сессия, у которой смысловой запрос падает по таймауту."""

    def __init__(self, fail: bool):
        self.fail = fail
        self.nested_entered = 0
        self.calls = 0

    def begin_nested(self):
        session = self

        class _Ctx:
            async def __aenter__(self):
                session.nested_entered += 1
                return self

            async def __aexit__(self, *exc):
                return False       # исключение идёт наружу — savepoint откатится

        return _Ctx()

    async def execute(self, stmt, params=None):
        self.calls += 1
        if self.fail and self.calls == 3:     # настройки, lock_timeout, сам ANN
            from sqlalchemy.exc import OperationalError
            raise OperationalError("SELECT …", {}, Exception("canceling statement due to statement timeout"))
        from unittest.mock import MagicMock
        res = MagicMock()
        res.all.return_value = [("row",)]
        return res


@pytest.mark.asyncio
async def test_ann_timeout_degrades_to_no_semantic_rows_instead_of_failing_search():
    """Ревью 13.09: без точки сохранения таймаут смыслового шага оборвал бы
    транзакцию, и поиск упал бы целиком вместо того, чтобы вернуть основную
    выборку."""
    from brain_search import ann
    s = _NestedSession(fail=True)
    rows = await ann.fetch_ann_rows(s, [0.1, 0.2, 0.3], "TRUE", {})
    assert rows == []
    assert s.nested_entered == 1


@pytest.mark.asyncio
async def test_ann_success_runs_inside_a_savepoint():
    from brain_search import ann
    s = _NestedSession(fail=False)
    rows = await ann.fetch_ann_rows(s, [0.1, 0.2, 0.3], "TRUE", {})
    assert rows == [("row",)]
    assert s.nested_entered == 1


# ─── потолок перебора при фильтре (прод 06.12.2026) ─────────────────────────


def test_iterative_scan_is_capped_per_transaction():
    """Без потолка pgvector перебирает до 20000 кортежей под фильтр проекта —
    7-13 с холодного heap, дольше statement_timeout: смысловой шаг на проде
    отваливался в каждом проектном поиске."""
    sql = str(vectors.ANN_SETTINGS_SQL)
    assert "set_config('hnsw.max_scan_tuples', :max_scan, true)" in sql
    assert vectors.ann_settings_params(300)["max_scan"] == str(vectors.ANN_MAX_SCAN_TUPLES)
    # нефильтрованный скан потолок не режет
    assert int(vectors.ann_settings_params(9000)["max_scan"]) == 9000


@pytest.mark.parametrize(("kw", "scoped"), [
    ({}, False),
    ({"source": "any"}, False),
    ({"source": "gmail"}, True),
    ({"project": SimpleNamespace(name="itstep")}, True),
    ({"time_range": (datetime(2026, 9, 1), datetime(2026, 9, 2))}, True),
])
def test_scoped_means_a_filter_beyond_the_world_event_guard(kw, scoped):
    from brain_search.retrieval_filters import is_scoped
    args = {"project": None, "time_range": None, **kw}
    assert is_scoped(args.pop("project"), args.pop("time_range"), **args) is scoped


class _RecordingSession(_NestedSession):
    def __init__(self):
        super().__init__(fail=False)
        self.params: list[dict] = []

    async def execute(self, stmt, params=None):
        self.params.append(params or {})
        return await super().execute(stmt, params)


@pytest.mark.asyncio
@pytest.mark.parametrize(("scoped", "ann_k"), [(False, ann.ANN_OVERSAMPLE),
                                                (True, ann.ANN_OVERSAMPLE_SCOPED)])
async def test_scoped_ann_takes_the_smaller_oversample(scoped, ann_k):
    s = _RecordingSession()
    await ann.fetch_ann_rows(s, [0.1, 0.2, 0.3], "TRUE", {"pname": "x"}, scoped=scoped)
    settings, _lock, query = s.params
    assert settings["ef"] == str(ann_k)
    assert query["ann_k"] == ann_k and query["pname"] == "x"


@pytest.mark.asyncio
async def test_project_search_asks_for_a_scoped_ann(monkeypatch):
    fetch = _patch_fetch(monkeypatch, semantic=[])
    await retrieval.fetch_candidates(
        ts_query="x:*", acc_words=[], time_range=None,
        project=SimpleNamespace(name="itstep"), q_vec=[0.1], limit=15)
    assert fetch.await_args.kwargs["scoped"] is True


def test_skip_log_names_the_driver_error_not_the_adapter_class():
    """SQLAlchemy сворачивает QueryCanceled, LockNotAvailable и OOM в один
    OperationalError — в логе должна быть исходная причина."""
    from sqlalchemy.exc import OperationalError

    class QueryCanceledError(Exception):
        pass

    class _Adapted(Exception):
        pass

    try:
        raise _Adapted("canceling statement") from QueryCanceledError()
    except _Adapted as adapted:
        err = OperationalError("SELECT", {}, adapted)
    assert ann._db_error_name(err) == "QueryCanceledError"
    assert ann._db_error_name(OperationalError("SELECT", {}, _Adapted())) == "_Adapted"
