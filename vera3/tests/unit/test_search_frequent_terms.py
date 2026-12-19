"""Частые слова вне полнотекста: «Что такое Wizardium?» на проде 12.12.2026 шло 7.8 с,
из них 7.0 — ts_rank по 55 тыс. совпадений префикса `так:*`."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_search import frequent_terms, retrieval
from brain_search.frequent_terms import drop_frequent_terms, informative_terms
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

    async def execute(self, stmt, params=None):
        if self.fail:
            raise OperationalError("EXPLAIN", {}, RuntimeError("down"))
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
async def test_fetch_candidates_searches_the_pruned_query(monkeypatch):
    monkeypatch.setattr(retrieval, "drop_frequent_terms", AsyncMock(return_value="Wizardium:*"))
    primary = AsyncMock(return_value=retrieval.Candidates([], "fts"))
    monkeypatch.setattr(retrieval, "_primary_and_semantic", primary)
    await retrieval.fetch_candidates(ts_query="такое:* | Wizardium:*", acc_words=[],
                                     time_range=None, project=None, q_vec=None, limit=10)
    assert primary.await_args.kwargs["ts_query"] == "Wizardium:*"
