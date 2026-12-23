"""Свежесть в ранжировании."""
from __future__ import annotations

from datetime import datetime, timedelta

from brain_search.recency import (
    BASE_WEIGHT,
    LATEST_WEIGHT,
    recency_bonus,
    recency_weight,
)
from brain_search.rows import Candidate
from brain_search.scoring import score_candidates

NOW = datetime(2026, 12, 12, 12)


def _cand(event_id: int, days_ago: int, rank: float = 0.0) -> Candidate:
    return Candidate(event_id, "telegram", str(event_id), NOW - timedelta(days=days_ago),
                     "text", None, None, rank, None)


def test_latest_questions_weigh_freshness_more():
    assert recency_weight("последний разговор с Ольгой") == LATEST_WEIGHT
    assert recency_weight("Что сейчас по кассе?") == LATEST_WEIGHT
    assert recency_weight("latest invoice") == LATEST_WEIGHT
    assert recency_weight("когда истекает виза") == BASE_WEIGHT


def test_bonus_halves_with_half_life_and_ignores_missing_dates():
    assert recency_bonus(NOW, 0.4, NOW) == 0.4
    assert abs(recency_bonus(NOW - timedelta(days=30), 0.4, NOW) - 0.2) < 1e-9
    assert recency_bonus("2026-12-12", 0.4, NOW) == 0.0


def test_newer_event_wins_only_when_weight_is_given():
    old, new = _cand(1, 200, rank=0.1), _cand(2, 1)

    plain = [c.id for _, c in score_candidates([old, new], None, [])]
    fresh = [c.id for _, c in score_candidates([old, new], None, [],
                                               recency=LATEST_WEIGHT, now=NOW)]

    assert plain == [1, 2]
    assert fresh == [2, 1]
