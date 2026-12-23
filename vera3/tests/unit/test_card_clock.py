"""Parts of a card's term: overlaps are counted once, gaps stay unknown, holding a card is not work."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from dashboard.console.card_clock import Plan, card_spans, first_plan, partition

T0 = datetime(2026, 12, 20, 9)
FIELDS = ("agent", "session", "by", "action", "until", "wait_s", "decision_owner", "qid", "status",
          "estimate_hours", "previous_hours", "run_state", "ci")


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def mark(minutes: float, kind: str, **fields) -> SimpleNamespace:
    return SimpleNamespace(**dict.fromkeys(FIELDS) | {"at": at(minutes), "kind": kind} | fields)


def minutes(events: list, end: float, lease_until: float | None = None, work: list | None = None) -> dict[str, float]:
    spans = card_spans(events, T0, at(end), None if lease_until is None else at(lease_until))
    spans["work"] = [(at(a), at(b)) for a, b in work or []]
    parts = partition(spans, T0, at(end))
    assert sum(parts.values(), timedelta()) == at(end) - T0
    return {name: value.total_seconds() / 60 for name, value in parts.items() if value}


def test_overlapping_parts_are_counted_once():
    events = [mark(10, "claimed"), mark(30, "waiting", wait_s=1200), mark(60, "qa_submitted"),
              mark(75, "qa_running", ci=(at(55), at(70))), mark(85, "qa_passed"), mark(95, "done")]
    assert minutes(events, 95, work=[(20, 40), (25, 35)]) == {
        "work": 20, "ci": 15, "waiting": 10, "review": 10, "check": 5, "release": 10, "held": 15, "queue": 10}


def test_a_gap_after_an_expired_lease_is_unknown():
    events = [mark(0, "claimed"), mark(10, "progress"), mark(60, "lease_expired"), mark(100, "claimed")]
    assert minutes(events, 120, lease_until=110) == {"held": 20, "queue": 40, "unknown": 60}


def test_questions_and_an_owner_pause_overlap():
    events = [mark(0, "claimed"), mark(10, "question", qid=1), mark(15, "question", qid=2),
              mark(20, "answered", qid=1), mark(25, "paused", by="owner"), mark(30, "answered", qid=2),
              mark(35, "resumed", by="owner"), mark(40, "done")]
    assert minutes(events, 40) == {"paused": 10, "blocked": 15, "held": 15}


def test_a_handoff_and_a_return_to_the_queue():
    events = [mark(0, "claimed"), mark(10, "handoff_offer", action="offer"), mark(20, "handoff_accept"),
              mark(30, "released", status="blocked"), mark(40, "unblocked"), mark(50, "claimed"), mark(60, "done")]
    assert minutes(events, 60) == {"handoff": 10, "blocked": 10, "queue": 10, "held": 30}


def test_time_between_closing_and_reopening_is_apart():
    events = [mark(5, "claimed"), mark(10, "done"), mark(30, "unblocked"), mark(40, "claimed"), mark(50, "done")]
    assert minutes(events, 50) == {"queue": 15, "held": 15, "closed": 20}


def test_the_first_estimate_never_changes():
    events = [mark(0, "claimed"), mark(5, "handoff_offer", action="offer", estimate_hours=9),
              mark(60, "progress", agent="dot", session="s", estimate_hours=2),
              mark(90, "progress", estimate_hours=5, previous_hours=2)]
    assert first_plan(events, 5) == Plan(2, at(60), "dot", "s", "progress", timedelta(hours=1))
    assert first_plan([mark(0, "claimed", estimate_hours=2)], 2).late == timedelta()
    assert first_plan([mark(9, "progress", estimate_hours=5, previous_hours=3)], 5) == Plan(3)
    assert first_plan([], 4) == Plan(4)
    assert first_plan([mark(0, "claimed")], None) is None


def test_a_late_row_does_not_hide_the_ones_after_it():
    events = [mark(0, "claimed"), mark(90, "progress"), mark(10, "released", status="open"), mark(30, "claimed"),
              mark(60, "done")]
    assert minutes(events, 60) == {"held": 40, "queue": 20}
