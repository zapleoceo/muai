"""Из чего сложился срок карточки: непересекающиеся части по отметкам журнала. Владение — не работа."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vera_shared.room.owner_block import (
    BY_OWNER,
    OWNER_LABELS,
    SNOOZE_ACTION,
    parse_snooze,
)

from dashboard.console.office_telemetry_timing import ENDS, STARTS

FINAL = ("done", "cancelled")
# A moment that belongs to several parts is counted once, in the first of them.
LAYERS = ("work", "ci", "closed", "paused", "blocked", "handoff", "waiting", "review", "check", "release",
          "held", "queue")
UNKNOWN = "unknown"
_REOPENS = (*STARTS, "recovered", "unblocked", "start_approved")
Span = tuple[datetime, datetime]


@dataclass(frozen=True)
class Plan:
    """The first estimate of the card. `at` is None when it was given before the journal kept estimates."""

    hours: float
    at: datetime | None = None
    agent: str | None = None
    session: str | None = None
    kind: str | None = None
    late: timedelta = timedelta()  # how long after the first take the estimate appeared


def first_plan(events: Iterable[Any], current: float | None) -> Plan | None:
    """Later revisions never change it. An offer of a handoff is not an estimate until it is accepted."""
    events = list(events)
    given = next((e for e in events if e.estimate_hours is not None and e.kind != "handoff_offer"), None)
    if given is None:
        return Plan(current) if current is not None else None
    if given.previous_hours is not None:
        return Plan(given.previous_hours)
    taken = next((e.at for e in events if e.kind in STARTS), given.at)
    return Plan(given.estimate_hours, given.at, given.agent, given.session, given.kind,
                max(given.at - taken, timedelta()))


def union(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def total(spans: Iterable[Span]) -> timedelta:
    return sum((end - start for start, end in union(spans)), timedelta())


def clip(spans: Iterable[Span], start: datetime, end: datetime) -> list[Span]:
    return [(max(a, start), min(b, end)) for a, b in spans if a < end and b > start]


class _Marks:
    def __init__(self) -> None:
        self.open: dict[tuple[str, Any], tuple[datetime, datetime | None]] = {}
        self.spans: dict[str, list[Span]] = defaultdict(list)

    def begin(self, layer: str, at: datetime, key: Any = None, cap: datetime | None = None) -> None:
        self.open.setdefault((layer, key), (at, cap))

    def finish(self, layer: str, at: datetime, key: Any = None) -> None:
        if found := self.open.pop((layer, key), None):
            start, cap = found
            self.spans[layer].append((start, min(at, cap) if cap else at))

    def finish_all(self, at: datetime, *layers: str) -> None:
        for layer, key in list(self.open):
            if not layers or layer in layers:
                self.finish(layer, at, key)


def _ownership(marks: _Marks, e: Any, seen: datetime) -> None:
    if e.kind in STARTS:
        marks.finish("queue", e.at)
        marks.finish("handoff", e.at)
        marks.finish("waiting", e.at, "holder")
        marks.begin("held", e.at)
    elif e.kind in ENDS:
        # The watchdog finds an expired lease later: the time after the last mark proves nothing.
        marks.finish("held", seen if e.kind == "lease_expired" else e.at)
        marks.finish("handoff", e.at)
        marks.finish("waiting", e.at, "holder")
        marks.finish("paused", e.at, "holder")
        marks.finish_all(e.at, "review", "check", "release")
        if e.status == "open" or e.kind == "recovered":
            marks.finish("blocked", e.at, "status")
        elif e.status == "blocked":
            marks.begin("blocked", e.at, "status")
        marks.begin("queue", e.at)


def _stops(marks: _Marks, e: Any) -> None:
    kind, at = e.kind, e.at
    if kind in ("paused", "resumed"):
        actor = BY_OWNER if e.by == BY_OWNER else "holder"
        if kind == "paused":
            marks.begin("paused", at, actor)
        else:
            marks.finish("paused", at, actor)
    elif kind == "watchdog_action" and e.action == SNOOZE_ACTION:
        marks.finish("paused", at, "snooze")
        if (until := parse_snooze({"until": e.until})) and until > at:
            marks.begin("paused", at, "snooze", until)
    elif kind == "waiting":
        who = BY_OWNER if e.decision_owner in OWNER_LABELS else "holder"
        marks.finish("waiting", at, who)
        known = isinstance(e.wait_s, int | float) and e.wait_s > 0
        marks.begin("waiting", at, who, at + timedelta(seconds=e.wait_s) if known else None)
    elif kind == "wait_resolved":
        marks.finish_all(at, "waiting")
    elif kind == "progress" and not e.run_state:
        marks.finish("waiting", at, "holder")
    elif kind == "question":
        marks.begin("blocked", at, ("question", e.qid))
    elif kind in ("answered", "question_closed", "ack_answer"):
        marks.finish("blocked", at, ("question", e.qid))
    elif kind == "blocked":
        marks.begin("blocked", at, "status")
    if kind in ("unblocked", "resumed", "start_approved"):
        marks.finish("blocked", at, "status")
    if kind == "handoff_offer":
        marks.finish("handoff", at)
        if e.action == "offer":
            marks.begin("handoff", at)


def _checks(marks: _Marks, e: Any, ci: Span | None) -> None:
    """`check` waits for the CI and for a reviewer, `release` lasts from the approval to the confirmed rollout."""
    if not e.kind.startswith("qa_") or e.kind == "qa_required":
        return
    if e.kind == "qa_submitted":
        marks.finish_all(e.at, "review", "check", "release")
        marks.begin("check", e.at)
    elif e.kind in ("qa_running", "qa_fallback"):
        marks.finish("check", e.at)
        marks.begin("review", e.at)
    else:
        marks.finish_all(e.at, "review", "check", "release")
        if e.kind == "qa_passed":
            marks.begin("release", e.at)
    if ci:
        marks.spans["ci"].append(ci)


def card_spans(events: Iterable[Any], created: datetime, end: datetime,
               lease_until: datetime | None) -> dict[str, list[Span]]:
    """Every part of the card before the overlaps are removed. `end` is the closing or the present moment."""
    marks = _Marks()
    marks.begin("queue", created)
    seen = created
    # A row may be written later than the moment it describes, so the order of ids is not the order of time.
    for e in sorted(events, key=lambda e: e.at):
        if e.at > end:
            break
        if e.kind in _REOPENS and ("closed", None) in marks.open:
            marks.finish("closed", e.at)
            marks.begin("queue", e.at)
        _ownership(marks, e, seen)
        _stops(marks, e)
        _checks(marks, e, e.ci)
        if e.kind in FINAL:
            marks.finish_all(e.at)
            marks.begin("closed", e.at)
        seen = e.at
    marks.finish("held", min(end, lease_until) if lease_until else seen)
    marks.finish_all(end)
    return marks.spans


def without(spans: list[Span], taken: list[Span]) -> list[Span]:
    """The part of `spans` that `taken` does not cover. Both are merged and sorted."""
    free = []
    for start, end in spans:
        for left, right in taken:
            if right <= start or left >= end:
                continue
            if left > start:
                free.append((start, left))
            start = max(start, right)
        if end > start:
            free.append((start, end))
    return free


def partition(spans: dict[str, list[Span]], start: datetime, end: datetime) -> dict[str, timedelta]:
    """Parts add up to the whole term exactly. A part without a single mark is absent, not zero."""
    taken: list[Span] = []
    parts: dict[str, timedelta] = {}
    for layer in LAYERS:
        if own := union(clip(spans.get(layer, ()), start, end)):
            free = without(own, taken)
            parts[layer] = total(free)
            taken = union([*taken, *free])
    if rest := end - start - total(taken):
        parts[UNKNOWN] = rest
    return parts
