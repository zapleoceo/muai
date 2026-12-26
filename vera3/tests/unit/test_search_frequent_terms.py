"""Частые слова вне полнотекста: «Что такое Wizardium?» на проде 12.12.2026 шло 7.8 с,
из них 7.0 — ts_rank по 55 тыс. совпадений префикса `так:*`."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_search import frequent_terms, pipeline, retrieval_select, search_service
from brain_search.budget import DEFAULT, LIVE
from brain_search.frequent_terms import drop_frequent_terms, informative_terms
from brain_search.models import SearchQuery
from sqlalchemy.exc import OperationalError

CORPUS = 570_000.0


def _plan(rows: float) -> str:
    return json.dumps([{"Plan": {"Node Type": "Bitmap Heap Scan", "Plan Rows": rows}}])


class _Scalar:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _Session:
    def __init__(self, estimates: dict[str, float] | None = None, *, dialect="postgresql",
                 fail: bool = False):
        self.estimates = estimates or {}
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
        self.fail = fail
        self.terms: list[str] = []
        self.limits: list = []

    async def execute(self, stmt, params=None):
        if self.fail:
            raise OperationalError("EXPLAIN", {}, RuntimeError("down"))
        if "set_config" in str(stmt):
            self.limits.append((str(stmt), params))
            return None
        if "reltuples" in str(stmt):
            return _Scalar(CORPUS)
        self.terms.append(params["term"])
        return _Scalar(_plan(self.estimates[params["term"]]))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _use(monkeypatch, session: _Session) -> _Session:
    monkeypatch.setattr(frequent_terms, "get_session", lambda: session)
    return session


def test_terms_above_the_share_are_dropped():
    assert informative_terms(["такое:*", "Wizardium:*"], [34_116, 17_231], CORPUS) \
        == ["Wizardium:*"]


def test_all_frequent_terms_keep_the_query():
    assert informative_terms(["a:*", "b:*"], [40_000, 50_000], CORPUS) == ["a:*", "b:*"]


def test_unanalyzed_table_keeps_the_query():
    assert informative_terms(["a:*", "b:*"], [10, 50_000], -1) == ["a:*", "b:*"]


def test_plan_rows_accepts_decoded_json():
    assert frequent_terms._plan_rows(json.loads(_plan(12))) == 12.0


@pytest.mark.asyncio
async def test_wizardium_question_loses_the_stemmed_prefix(monkeypatch):
    s = _use(monkeypatch, _Session({"такое:*": 34_116, "Wizardium:*": 17_231}))
    assert await drop_frequent_terms("такое:* | Wizardium:*") == "Wizardium:*"
    assert s.terms == ["такое:*", "Wizardium:*"]


@pytest.mark.asyncio
async def test_ordinary_terms_pass_unchanged(monkeypatch):
    _use(monkeypatch, _Session({"аренда:*": 27_213, "виллы:*": 2_979}))
    assert await drop_frequent_terms("аренда:* | виллы:*") == "аренда:* | виллы:*"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "Hetzner:*"])
async def test_single_term_needs_no_estimate(monkeypatch, query):
    s = _use(monkeypatch, _Session(fail=True))
    assert await drop_frequent_terms(query) == query
    assert s.terms == []


@pytest.mark.asyncio
async def test_non_postgres_keeps_the_query(monkeypatch):
    _use(monkeypatch, _Session(dialect="sqlite", fail=True))
    assert await drop_frequent_terms("a:* | b:*") == "a:* | b:*"


@pytest.mark.asyncio
async def test_failed_estimate_keeps_the_query(monkeypatch, caplog):
    _use(monkeypatch, _Session(fail=True))
    assert await drop_frequent_terms("a:* | b:*") == "a:* | b:*"
    assert "оценка частоты слов не удалась" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [LIVE, DEFAULT])
async def test_estimate_runs_under_the_search_budget(monkeypatch, budget):
    s = _use(monkeypatch, _Session({"a:*": 1, "b:*": 2}))
    await drop_frequent_terms("a:* | b:*", budget)
    statement = [int(p["ms"]) for sql, p in s.limits if "statement_timeout" in sql]
    assert len(statement) == 3 and 0 < max(statement) <= budget.side_step_ms   # статистика и каждое слово
    assert sum("lock_timeout" in sql for sql, _ in s.limits) == 1


QUESTION = "о чём договор аренды виллы"


@pytest.fixture
def pruned(monkeypatch):
    """Запрос после отсева и что получила выборка — у обоих, кто зовёт `fetch_candidates`."""
    drop = AsyncMock(return_value="виллы:*")
    fetch = AsyncMock(side_effect=lambda **_: retrieval_select.Candidates([], "fts"))
    for module in (pipeline, search_service):
        monkeypatch.setattr(module, "drop_frequent_terms", drop)
        monkeypatch.setattr(module, "fetch_candidates", fetch)
        monkeypatch.setattr(module, "embed_query", AsyncMock(return_value=None))
    return drop, fetch


@pytest.mark.asyncio
async def test_run_search_prunes_once_for_both_branches(monkeypatch, pruned):
    drop, fetch = pruned
    pool = AsyncMock(return_value=[])
    monkeypatch.setattr(search_service, "person_pool", pool)
    await search_service.run_search(SearchQuery(q=QUESTION, retrieve_only=True, budget="live"))
    drop.assert_awaited_once()
    assert drop.await_args.args[1] is LIVE
    assert fetch.await_args.kwargs["ts_query"] == "виллы:*"
    assert pool.await_args.kwargs["ts_query"] == "виллы:*"


@pytest.mark.asyncio
async def test_agent_search_keeps_the_pruning(pruned):
    drop, fetch = pruned
    await pipeline.search_ranked(QUESTION, limit=5)
    drop.assert_awaited_once()
    assert fetch.await_args.kwargs["ts_query"] == "виллы:*"


@pytest.mark.asyncio
async def test_exact_requests_need_no_estimate(pruned):
    drop, _ = pruned
    await search_service.run_search(SearchQuery(q="событие id 510826", retrieve_only=True))
    await pipeline.search_ranked("событие id 510826", limit=5)
    drop.assert_not_awaited()
