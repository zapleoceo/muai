"""Человек из вопроса: распознавание имени и подъём его событий."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_search import person_search
from brain_search.person_names import name_tokens, stem, stem_pattern
from brain_search.retrieval import Candidates
from brain_search.rows import Candidate
from brain_search.scoring import score_candidates
from sqlalchemy.exc import OperationalError

NOW = datetime(2026, 12, 12, 12)


def _cand(event_id: int, days_ago: int, rank: float = 0.0) -> Candidate:
    return Candidate(event_id, "telegram", str(event_id), NOW - timedelta(days=days_ago),
                     "text", None, None, rank, None)


def test_name_tokens_skip_the_first_word_and_short_words():
    assert name_tokens("Последний разговор с Ольгой Крячко") == ["Ольгой", "Крячко"]
    assert name_tokens("последние сообщения от Ли Визардиум") == ["Визардиум"]
    assert name_tokens("Hetzner invoice") == []


def test_stems_drop_case_endings():
    assert stem("Ольгой") == "ольг"
    assert stem("Вадимом") == "вадим"
    assert stem("Ли") == "ли"


def test_cyrillic_stem_also_matches_latin_spelling():
    pattern = re.compile(stem_pattern("Кудрявцевым"), re.IGNORECASE)
    assert pattern.search("Vadim Kudryavtsev")
    assert pattern.search("Кудрявцев Вадим")
    assert re.compile(stem_pattern("Нерозя"), re.IGNORECASE).search("Igor Nerozya")


def test_focus_lifts_the_persons_events_and_keeps_freshness_to_them():
    fresh_other, old_person, new_person = _cand(1, 1, rank=0.3), _cand(2, 200), _cand(3, 5)
    ranked = [c.id for _, c in score_candidates(
        [fresh_other, old_person, new_person], None, [], recency=0.5, now=NOW,
        focus=frozenset({2, 3}))]
    assert ranked == [3, 2, 1]


def test_without_focus_ranking_is_unchanged():
    rows = [_cand(1, 1, rank=0.3), _cand(2, 200)]
    plain = [c.id for _, c in score_candidates(rows, None, [], recency=0.5, now=NOW)]
    assert plain == [1, 2]


@pytest.mark.asyncio
async def test_lookup_failure_gives_no_focus(monkeypatch):
    monkeypatch.setattr(person_search, "resolve_people",
                        AsyncMock(side_effect=OperationalError("x", {}, Exception())))
    assert await person_search.person_pool("с Ольгой Крячко", ts_query="", q_vec=None) == []


def test_person_pool_goes_first_and_becomes_the_focus():
    found = Candidates([_cand(1, 1), _cand(2, 3)], "fts")
    focus = person_search.merge_focus(found, [_cand(2, 3), _cand(9, 50)])
    assert focus == frozenset({2, 9})
    assert [c.id for c in found.rows] == [2, 9, 1]
    assert person_search.merge_focus(found, []) == frozenset()


def test_person_sql_reads_only_the_persons_events():
    from brain_search.person_rows import person_rows_sql

    sql = str(person_rows_sql(with_words=True, with_vec=True))
    assert "entity_id IN" in sql and "ORDER BY lnk.event_id DESC" in sql
    assert "ts_rank" in sql and "embedding_vec" in sql
    assert "ts_rank" not in str(person_rows_sql(with_words=False, with_vec=False))


@pytest.mark.asyncio
async def test_people_lookup_goes_through_the_graph_repository(monkeypatch):
    from brain_search import person_scope

    seen: list[str] = []

    async def fake(pattern: str) -> list[tuple[int, str]]:
        seen.append(pattern)
        return [(7, "Vadim Kudryavtsev vadim")]

    async def owner() -> int:
        return 18

    monkeypatch.setattr(person_scope, "find_people_by_name_pattern", fake)
    monkeypatch.setattr(person_scope, "owner_entity_id", owner)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, *_a, **_k):
            class _R:
                def all(self):
                    return [(7, 12)]
            return _R()

    monkeypatch.setattr(person_scope, "get_session", lambda: _Session())
    assert await person_scope.resolve_people("о чём договорились с Вадимом Кудрявцевым") == [7]
    assert seen and seen[0].startswith(r"\m(")


def test_person_sql_applies_the_main_contract_before_the_limit():
    from brain_search.person_rows import person_rows_sql
    from brain_search.retrieval_filters import semantic_filter

    allowed, params = semantic_filter(SimpleNamespace(name="itstep"),
                                      (NOW - timedelta(days=30), NOW))
    sql = str(person_rows_sql(with_words=False, with_vec=False, allowed=allowed))
    ids = sql[sql.index("WITH ids AS"):sql.index("pool AS")]
    assert "lnk.scope_ok" in ids and allowed in ids and ids.index(allowed) < ids.index("LIMIT")
    assert ":pname" in allowed and ":t_start" in allowed and "hidden" in allowed
    assert {"pname", "t_start", "t_end"} <= set(params)


@pytest.mark.asyncio
async def test_person_pool_passes_project_and_window(monkeypatch):
    seen: dict = {}

    async def fake_rows(_s, people, **kwargs):
        seen.update(kwargs, people=people)
        return []

    monkeypatch.setattr(person_search, "resolve_people", AsyncMock(return_value=[7]))
    monkeypatch.setattr(person_search, "fetch_person_rows", fake_rows)
    project, window = SimpleNamespace(name="itstep"), (NOW - timedelta(days=7), NOW)
    await person_search.person_pool("с Ольгой Крячко", ts_query="", q_vec=None,
                                    project=project, time_range=window)
    assert seen["project"] is project and seen["time_range"] == window and seen["people"] == [7]
