"""Recorded runs of a card. Holding is known from the lease, work only between a recorded start and a recorded end."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vera_shared.room.work_start import CLAIMS
from vera_shared.timeutil import parse_iso_naive

#: a card changes hands here, a run never goes on across it. A `rebind` continues the holding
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


def work_spans(raw: Any) -> tuple[tuple[datetime, datetime], ...]:
    """Stored work boundaries. Anything incomplete or out of order means that the time is unknown."""
    try:
        spans = tuple((parse_iso_naive(began), parse_iso_naive(end)) for began, end in raw or ())
        points = [point for span in spans for point in span]
        return spans if points == sorted(points) else ()
    except (AttributeError, TypeError, ValueError):
        return ()


def read_runs(events: Iterable[Any]) -> list[RunSpan]:
    """Marks of a session and work boundaries a Broker run brought with its result. Both count only from the holder
    and under the lease in force."""
    runs: list[RunSpan] = []
    fence = holder = None
    began: tuple[str, datetime] | None = None

    def finish(at: datetime | None, stopped: bool) -> None:
        nonlocal began
        if began:
            runs.append(RunSpan(*began, at, stopped))
        began = None

    for e in events:
        if e.kind in TAKEN | LEFT | TAKEN_AWAY:
            finish(e.at, False)
            fence = None
        if e.kind in LEASES:
            fence, holder = getattr(e, "fencing_token", None), e.agent
        if fence is None or getattr(e, "fencing_token", None) != fence or e.agent != holder:
            continue
        state = getattr(e, "run", None)
        if state == "start":
            finish(e.at, False)
            began = e.agent, e.at
        elif state == "stop":
            finish(e.at, True)
        runs += [RunSpan(e.agent, *span, True) for span in work_spans(getattr(e, "work", None))]
    finish(None, False)
    return runs
