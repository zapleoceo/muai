"""Человек из вопроса: распознавание имени и подъём его событий."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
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
async def test_lookup_failure_leaves_the_pool_as_is(monkeypatch):
    monkeypatch.setattr(person_search, "resolve_people",
                        AsyncMock(side_effect=OperationalError("x", {}, Exception())))
    found = Candidates([_cand(1, 1)], "fts")
    assert await person_search.person_focus("с Ольгой Крячко", found) == (found, frozenset())
