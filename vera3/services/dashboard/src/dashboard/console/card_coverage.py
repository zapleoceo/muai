"""Сколько времени владения карточкой покрыто отмеченной работой. Молчание — неизвестное время, а не работа."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from dashboard.console.card_clock import Span, clip, total, union, without
from dashboard.console.office_telemetry_timing import ENDS, STARTS, agent_label
from dashboard.console.office_telemetry_work import WorkRun

#: Taking a card and starting a run are two requests, so are the stop and the finish: their moments never match.
#: This much of a whole holding may stay unmarked, and it is not an allowance for work.
MARK_GAP = timedelta(minutes=1)
#: Recorded stops of the holder. CI alone and the rollout after the approval do not prove that it waited.
WAITS = ("paused", "blocked", "handoff", "waiting", "check", "review")


@dataclass(frozen=True)
class Holding:
    """One continuous holding. `lost`: its end was not recorded, `end` is the last mark that proves it, `over` is when
    the next record showed that it had ended."""

    agent: str
    instance: str
    start: datetime
    end: datetime
    lost: bool = False
    over: datetime | None = None

    @property
    def limit(self) -> datetime:
        return self.over or self.end

    def owns(self, run: WorkRun) -> bool:
        """A run belongs to the one holding in which it began, even when the same session takes the card again: no
        record says that the run went on. A run without a session names no worker, so its holding is all that is known."""
        return (agent_label(run.agent) == self.agent and self.start <= run.start < self.limit
                and run.session in (None, self.instance))


@dataclass(frozen=True)
class Coverage:
    """`marked` + `waited` + `unmarked` is the whole holding. `reported`: it has a finished run with boundaries."""

    holding: Holding
    marked: timedelta
    waited: timedelta
    reported: bool

    @property
    def unmarked(self) -> timedelta:
        return self.holding.end - self.holding.start - self.marked - self.waited

    @property
    def full(self) -> bool:
        return self.reported and not self.holding.lost and self.unmarked <= MARK_GAP


def holdings(events: Iterable[Any], end: datetime, lease_until: datetime | None) -> list[Holding]:
    """`events` are in the order of time. A rebind of the same instance goes on with its holding."""
    found: list[Holding] = []
    held: Holding | None = None
    seen = end
    for event in events:
        if event.at > end:
            break
        starts = event.kind in STARTS and event.agent
        taker = (agent_label(event.agent), event.taker or "") if starts else None
        same = held and event.kind == "rebind" and taker == (held.agent, held.instance)
        if (starts or event.kind in ENDS) and not same:
            if held:
                # A lease that ran out is noticed later, by the watchdog or by the next claim.
                lost = event.kind in ("lease_expired", "claimed")
                found.append(replace(held, end=seen if lost else event.at, lost=lost, over=event.at))
            held = Holding(*taker, event.at, event.at) if taker else None
        seen = event.at
    if held:
        last = max(held.start, min(end, lease_until)) if lease_until else seen
        found.append(replace(held, end=last, lost=lease_until is None))
    return found


def within(run: WorkRun, held: Iterable[Holding]) -> WorkRun:
    """The run without the work after its holding. Recorded work that fits no known holding stays as it is."""
    holding = next((h for h in held if h.owns(run)), None)
    if holding is None or not run.work:
        return run
    pieces = clip(run.work, holding.start, holding.limit)
    return replace(run, work=tuple(pieces) or ((run.start, run.start),))  # a known zero is not an unknown


def cover(holding: Holding, runs: Iterable[WorkRun], waits: Iterable[Span]) -> Coverage:
    """Only finished runs the holding `owns` count, clipped to it and without overlaps."""
    own = [run for run in runs if run.work and holding.owns(run)]
    pieces = clip([span for run in own for span in run.work], holding.start, holding.end)
    # The Broker records when a run was sent and when its result came: the rest of it is a queue.
    queued = [(run.start, run.received) for run in own if run.received]
    waited = without(union(clip([*waits, *queued], holding.start, holding.end)), union(pieces))
    return Coverage(holding, total(pieces), total(waited), bool(pieces))


def holding_row(covers: list[Coverage]) -> dict[str, Any] | None:
    """Seconds of all holdings. What no record tells is None; `at_least` marks lower bounds."""
    if not covers:
        return None
    lost = any(c.holding.lost for c in covers)
    held, marked, waited = (round(sum(parts, timedelta()).total_seconds()) for parts in (
        [c.holding.end - c.holding.start for c in covers], [c.marked for c in covers], [c.waited for c in covers]))
    unmarked = held - marked - waited
    return {"seconds": held, "marked": marked if any(c.reported for c in covers) else None, "waited": waited,
            "unmarked": None if lost and not unmarked else unmarked, "at_least": lost}
