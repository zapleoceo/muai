"""Recorded runs of a card. Holding is known from the lease, work only between a recorded start and a recorded end."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vera_shared.room.owner_block import BY_OWNER
from vera_shared.room.work_law import Span
from vera_shared.room.work_start import CLAIMS
from vera_shared.timeutil import parse_iso_naive

#: a card changes hands here, a run never goes on across it. A `rebind` of the same instance continues the holding
TAKEN = {"claimed", "handoff_accept"}
LEFT = {"released", "done", "lease_expired"}
#: the lease is taken away without a word of the holder
TAKEN_AWAY = {"recovered", "cancelled"}
LEASES = {*CLAIMS, *TAKEN}


@dataclass(frozen=True)
class RunSpan:
    """`stopped` is false if the end was never recorded: then `end` is where the holding ended, None if it goes on."""

    agent: str
    start: datetime
    end: datetime | None
    stopped: bool

    def covers(self, at: datetime) -> bool:
        return self.start <= at and (self.end is None or at < self.end)


def run_number(raw: Any) -> int | None:
    """The number of a run as text or as a number. Anything else in an old record names no run."""
    text = str(raw)
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None


def pause_spans(events: Iterable[Any], now: datetime) -> list[Span]:
    """Explicit pauses, from `paused` to `resumed` of the same person. The holder's one also ends with his holding."""
    found: list[Span] = []
    paused: dict[str, datetime] = {}
    for e in events:
        who = e.agent or ""
        if e.kind == "paused":
            paused.setdefault(who, e.at)
        ended = {who} if e.kind == "resumed" else set(paused) - {BY_OWNER} if e.kind in TAKEN | LEFT | TAKEN_AWAY else ()
        found += [(paused.pop(name), e.at) for name in ended if name in paused]
    return found + [(start, now) for start in paused.values()]


def work_spans(raw: Any) -> tuple[tuple[datetime, datetime], ...]:
    """Stored work boundaries. Anything incomplete or out of order means that the time is unknown."""
    try:
        spans = tuple((parse_iso_naive(began), parse_iso_naive(end)) for began, end in raw or ())
        points = [point for span in spans for point in span]
        return spans if points == sorted(points) else ()
    except (AttributeError, TypeError, ValueError):
        return ()


@dataclass
class _Holding:
    agent: str
    instance: str
    start: datetime
    end: datetime | None = None


@dataclass
class _Sent:
    """A Broker run. The line of its result may be written by a later holder, so only the submitter owns the work."""

    owner: str | None = None
    began: datetime | None = None
    work: tuple[tuple[datetime, datetime], ...] = ()

    def note(self, e: Any) -> None:
        started = e.sent_state == "started"
        self.owner = self.owner or e.sent_by or (e.agent if started else None)
        self.began = self.began or (e.at if started else None)
        self.work = self.work or work_spans(e.work)

    def spans(self, holdings: Iterable[_Holding]) -> Iterable[RunSpan]:
        """Work belongs to the one holding in which the run began, as in `card_coverage.cover`."""
        began = self.began or (self.work[0][0] if self.work else None)
        for held in holdings:
            if began and held.agent == self.owner and held.start <= began and (held.end is None or began < held.end):
                for start, end in self.work:
                    start, end = max(start, held.start), min(end, held.end or end)
                    if start < end:
                        yield RunSpan(held.agent, start, end, True)


def read_runs(events: Iterable[Any]) -> list[RunSpan]:
    """Marks of a session and work boundaries a Broker run brought with its result. Both count only if the holder
    wrote them under the lease in force."""
    runs: list[RunSpan] = []
    holdings: list[_Holding] = []
    sent: dict[int, _Sent] = {}
    fence: int | None = None
    held: _Holding | None = None
    began: tuple[str, datetime] | None = None
    number: Any = None

    def finish(at: datetime | None, stopped: bool) -> None:
        nonlocal began
        if began:
            runs.append(RunSpan(*began, at, stopped))
        began = None

    for e in events:
        taker = (e.agent, getattr(e, "taker", None) or "")
        moved = e.kind == "rebind" and held and taker != (held.agent, held.instance)
        if moved or e.kind in TAKEN | LEFT | TAKEN_AWAY:
            finish(e.at, False)
            if held:
                held.end = e.at
            fence = held = None
        if e.kind in LEASES:
            fence = getattr(e, "fencing_token", None)
            if held is None:
                held = _Holding(*taker, e.at)
                holdings.append(held)
        if fence is None or held is None or getattr(e, "fencing_token", None) != fence or e.agent != held.agent:
            continue
        state = getattr(e, "run", None)
        if state == "start":
            finish(e.at, False)
            began, number = (e.agent, e.at), getattr(e, "mark_id", None)
        elif state == "stop" and (number is None or run_number(e.stops) == number):
            finish(e.at, True)
        run = run_number(getattr(e, "sent_id", None))
        if run is not None and e.sent_state in ("started", "settled"):
            sent.setdefault(run, _Sent()).note(e)
    finish(None, False)
    return [*runs, *(span for run in sent.values() for span in run.spans(holdings))]
