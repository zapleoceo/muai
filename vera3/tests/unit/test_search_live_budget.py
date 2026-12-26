"""Живой поиск (`retrieve_only`) укладывается в секунды: шаги параллельно, бюджет
времени, ранг после фильтра, account без ILIKE. Прод 08.12.2026: «где отдыхал летом»
с author_ids=[18] — 5-6 с, «где жил в Бали» — 45 с. Данные синтетические."""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from brain_search import (
    accounts,
    ann,
    budget,
    retrieval_primary,
    retrieval_select,
    semantic,
)
from brain_search.rows import Candidate
from sqlalchemy.exc import DBAPIError, OperationalError


def _cand(eid: int, sim: float | None) -> Candidate:
    return Candidate(id=eid, source="gmail", source_event_id=f"s{eid}",
                     occurred_at=datetime(2026, 12, 1), content_text="t", importance=None,
                     embedding=None, rank=0.0, account="", vec_sim=sim)


class QueryCanceledError(Exception):
    """Подставка asyncpg.QueryCanceledError (statement_timeout)."""


class LockNotAvailableError(Exception):
    pass


def _db_error(cause: type[Exception]) -> DBAPIError:
    try:
        raise OperationalError("SELECT", {}, Exception("x")) from cause()
    except OperationalError as e:
        e.orig.__cause__ = cause()
        return e


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self):
        self.params: list[dict] = []

    def begin_nested(self):
        return _Savepoint()

    async def execute(self, _stmt, params=None):
        self.params.append(params or {})


# ─── account без ILIKE ──────────────────────────────────────────────────────


def test_matching_accounts_is_a_case_insensitive_substring():
    known = ["petrov_d@itstep.org", "ops@veranda.my", "userbot"]
    assert accounts.matching_accounts(known, ["ItStep"]) == ["petrov_d@itstep.org"]
    assert accounts.matching_accounts(known, ["бали"]) == []


@pytest.mark.asyncio
async def test_no_proper_nouns_means_no_account_query():
    s = AsyncMock()
    assert await accounts.fetch_matching_accounts(s, []) == []
    s.execute.assert_not_awaited()


# ─── ранг после фильтра и потолок свежих ────────────────────────────────────


def test_ranked_select_fences_the_filter_before_the_rank():
    sql = str(retrieval_select._select(extra_cols="ts_rank(x) AS rank", join="LEFT JOIN",
                                       where="a = 1", order="rank DESC", limit_sql="200",
                                       fenced=True))
    assert "FROM (SELECT * FROM events WHERE a = 1 OFFSET 0) events" in sql


def test_fence_only_under_a_people_filter():
    """Без фильтра людей ограда теряла параллельный план (2 → 10 с на проде)."""
    assert retrieval_primary._fenced_rank(" AND EXISTS (…)") is True
    assert retrieval_primary._fenced_rank("") is False


def test_plain_select_is_unchanged():
    sql = str(retrieval_select._select(extra_cols="0.0 AS rank", join="LEFT JOIN",
                                       where="a = 1", order="id", limit_sql="5"))
    assert "OFFSET 0" not in sql and "WHERE a = 1" in sql


# ─── бюджет полнотекста ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fts_over_budget_falls_back_to_the_query_without_words(monkeypatch):
    calls: list[str] = []

    async def _primary(_s, *, ts_query, with_vec, **_kw):
        calls.append(ts_query)
        if ts_query:
            raise _db_error(QueryCanceledError)
        return retrieval_select.Candidates([_cand(5, None)], "vector+recent")

    monkeypatch.setattr(retrieval_primary, "_primary", _primary)
    s = _Session()
    found, with_vec = await retrieval_primary._primary_within(
        s, fts_timeout_ms=1500, ts_query="жил:*", acc_words=[], time_range=None,
        project=None, q_vec=[0.1], limit=8)
    assert found.mode == "vector+recent" and with_vec is True
    assert calls == ["жил:*", ""], "таймаут не должен повторять запрос без вектора"
    assert {"timeout": "1500"} in s.params


@pytest.mark.asyncio
async def test_lock_still_degrades_to_no_vector_under_a_budget(monkeypatch):
    modes: list[bool] = []

    async def _primary(_s, *, with_vec, **_kw):
        modes.append(with_vec)
        if with_vec:
            raise _db_error(LockNotAvailableError)
        return retrieval_select.Candidates([], "fts")

    monkeypatch.setattr(retrieval_primary, "_primary", _primary)
    _found, with_vec = await retrieval_primary._primary_within(
        _Session(), fts_timeout_ms=1500, ts_query="x:*", acc_words=[], time_range=None,
        project=None, q_vec=[0.1], limit=8)
    assert modes == [True, False] and with_vec is False


@pytest.mark.asyncio
async def test_without_budget_there_is_no_statement_timeout(monkeypatch):
    monkeypatch.setattr(retrieval_primary, "_primary",
                        AsyncMock(return_value=retrieval_select.Candidates([], "fts")))
    s = _Session()
    await retrieval_primary._primary_within(s, ts_query="x:*", acc_words=[], time_range=None,
                                            project=None, q_vec=None, limit=8)
    assert not any("timeout" in p for p in s.params)


def test_live_budget_is_tighter_than_the_default():
    assert budget.DEFAULT.fts_timeout_ms > budget.LIVE.fts_timeout_ms
    assert budget.DEFAULT.ann_timeout_ms is None
    assert budget.LIVE.fts_timeout_ms and budget.LIVE.ann_timeout_ms
    assert budget.LIVE.ann_timeout_ms < ann.vectors.ANN_STATEMENT_TIMEOUT_MS
    assert budget.LIVE.ann_scoped_k < ann.ANN_OVERSAMPLE_SCOPED


# ─── смысловой шаг: две ноги параллельно ────────────────────────────────────


def test_merge_legs_keeps_the_best_similarity_per_event():
    merged = semantic.merge_legs([_cand(1, 0.5), _cand(2, 0.9)],
                                 [_cand(1, 0.95), _cand(3, 0.1)])
    assert [(c.id, c.vec_sim) for c in merged] == [(1, 0.95), (2, 0.9), (3, 0.1)]


def test_merge_legs_caps_at_the_pool():
    merged = semantic.merge_legs([_cand(i, i / 1000) for i in range(ann.ANN_POOL + 5)])
    assert len(merged) == ann.ANN_POOL and merged[0].id == ann.ANN_POOL + 4


@pytest.mark.asyncio
async def test_event_and_chunk_legs_run_concurrently(monkeypatch):
    started: list[bool] = []
    both = asyncio.Event()

    async def _leg(_q, _w, _p, *, scoped, chunks, timeout_ms, scoped_k):
        started.append(chunks)
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        return [_cand(10 if chunks else 11, 0.5 if chunks else 0.4)]

    monkeypatch.setattr(semantic, "chunk_ann_available", AsyncMock(return_value=True))
    monkeypatch.setattr(semantic, "_leg", _leg)
    rows = await semantic.fetch_semantic([0.1], "TRUE", {}, scoped=True,
                                         timeout_ms=2000, scoped_k=150)
    assert sorted(started) == [False, True]
    assert [r.id for r in rows] == [10, 11]


@pytest.mark.asyncio
async def test_ann_leg_takes_the_live_timeout_and_scoped_k():
    s = _Session()

    class _Res:
        def all(self):
            return []

    async def execute(_stmt, params=None):
        s.params.append(params or {})
        return _Res()

    s.execute = execute
    await ann.fetch_ann_rows(s, [0.1, 0.2, 0.3], "TRUE", {}, scoped=True,
                             timeout_ms=2000, scoped_k=150)
    settings, lock, query = s.params
    assert settings["timeout"] == "2000" and settings["ef"] == "150"
    assert "lock_timeout" in lock and query["ann_k"] == 150


@pytest.mark.asyncio
async def test_scoped_k_does_not_shrink_an_unscoped_scan():
    s = _Session()

    class _Res:
        def all(self):
            return []

    async def execute(_stmt, params=None):
        s.params.append(params or {})
        return _Res()

    s.execute = execute
    await ann.fetch_ann_rows(s, [0.1], "TRUE", {}, scoped=False, scoped_k=150)
    assert s.params[-1]["ann_k"] == ann.ANN_OVERSAMPLE
