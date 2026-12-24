"""Runs of a session inside the holding of a card. Holding is known from the lease, work only between two marks."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vera_shared.room.work_start import CLAIMS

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


def read_runs(events: Iterable[Any]) -> tuple[list[RunSpan], set[int]]:
    """Runs and the places of the events that opened a holding with a run in it. A mark counts under the lease in force."""
    runs: list[RunSpan] = []
    measured: set[int] = set()
    fence = taken = None
    began: tuple[str, datetime] | None = None

    def finish(at: datetime | None, stopped: bool) -> None:
        nonlocal began
        if began:
            runs.append(RunSpan(*began, at, stopped))
        began = None

    for place, e in enumerate(events):
        if e.kind in TAKEN | LEFT | TAKEN_AWAY:
            finish(e.at, False)
            taken, fence = (place if e.kind in TAKEN else None), None
        if e.kind in LEASES:
            fence = getattr(e, "fencing_token", None)
        state = getattr(e, "run", None)
        if state is None or taken is None or fence is None or e.fencing_token != fence:
            continue
        if state == "start":
            finish(e.at, False)
            began = e.agent, e.at
            measured.add(taken)
        elif state == "stop":
            finish(e.at, True)
    finish(None, False)
    return runs, measured
