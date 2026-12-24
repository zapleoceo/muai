"""Работа сессий в приложении: отмеченные ими начало и конец (`session_run`) и время без двойного счёта."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from dashboard.console.card_clock import Span, total, union, without
from dashboard.console.card_tokens import Receipt
from dashboard.console.office_telemetry_timing import STARTS, agent_label
from dashboard.console.office_telemetry_work import WorkRun

SOURCE = "office_session"
#: a run that began later than this after the taking says nothing about the work before it
LATE_REPORT = timedelta(hours=1)


@dataclass(frozen=True)
class SessionRun:
    """`number` is the event of the start. Without an end the time is unknown. `parts` counts reported models."""

    number: int
    agent: str
    instance: str
    stage: str
    start: datetime
    end: datetime | None = None
    parts: int = 0

    @property
    def keys(self) -> list[str]:
        return [f"session:{self.number}:{part}" for part in range(self.parts)]

    @property
    def work(self) -> WorkRun:
        """A run without an end has no boundaries, like a Broker run without them."""
        spans = ((self.start, self.end),) if self.end is not None else ()
        return WorkRun(self.agent, SOURCE, self.start, spans, stage=self.stage, session=self.instance)


@dataclass(frozen=True)
class SpentRun:
    """A finished run with reported tokens on any card. The card is only compared, never shown."""

    number: int
    task_id: str
    agent: str
    instance: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class WorkSpan:
    """Confirmed time of one card, already without overlaps of the same agent. `session` is None for the Broker."""

    agent: str
    stage: str
    session: str | None
    start: datetime
    end: datetime


def session_runs(events: Iterable[Any]) -> list[SessionRun]:
    runs: dict[int, SessionRun] = {}
    for event in events:
        mark = event.session_run
        if not mark:
            continue
        if mark["state"] == "start":
            runs[event.id] = SessionRun(event.id, event.agent, mark["instance"], mark["stage"], event.at)
        elif (run := runs.get(mark["run_id"])) and run.end is None:
            runs[run.number] = replace(run, end=event.at, parts=len(mark["usage"]))
    return list(runs.values())


def silent_agents(events: Iterable[Any], runs: Iterable[SessionRun], brokers: set[str]) -> list[str]:
    """Agents with an unfinished run or with a holding of the card in which no finished run began in time.

    A session may take the card again after a return, so one report never covers its other holdings.
    A first run later than `LATE_REPORT` leaves the time before it unknown: seconds would stand for hours.
    `events` are in the order of time. A rebind of the same instance goes on with its holding."""
    by_number = {run.number: run for run in runs}
    silent = {agent_label(run.agent) for run in by_number.values() if run.end is None}
    held: tuple[str, str] | None = None
    since: datetime | None = None
    reported = True
    for event in events:
        if event.kind in STARTS and event.agent:
            taker = agent_label(event.agent), event.taker or ""
            if event.kind == "rebind" and taker == held:
                continue
            if held and not reported:
                silent.add(held[0])
            held, since, reported = taker, event.at, agent_label(event.agent) in brokers
        elif (run := by_number.get(event.id)) and (agent_label(run.agent), run.instance) == held:
            in_time = since is not None and event.at - since <= LATE_REPORT
            reported = reported or (run.end is not None and in_time)
    if held and not reported:
        silent.add(held[0])
    return sorted(silent)


def dated(receipts: Iterable[Receipt], runs: Iterable[SessionRun]) -> list[Receipt]:
    """Tokens belong to the stage in which the run began, like its time, not to the moment of the report."""
    starts = {key: run.start for run in runs for key in run.keys}
    return [replace(receipt, at=starts.get(receipt.key, receipt.at)) for receipt in receipts]


def without_tokens(runs: Iterable[SessionRun], receipts: Iterable[Receipt]) -> int:
    kept = {receipt.key for receipt in receipts}
    return sum(run.end is not None and not (run.parts and kept.issuperset(run.keys)) for run in runs)


def shared_runs(spent: Iterable[SpentRun]) -> set[int]:
    """Runs of one session on different cards that overlap: the same answers may be in the tokens of both."""
    sessions: dict[tuple[str, str], list[SpentRun]] = defaultdict(list)
    for run in spent:
        sessions[run.agent, run.instance].append(run)
    found: set[int] = set()
    for runs in sessions.values():
        runs.sort(key=lambda run: run.start)
        for place, first in enumerate(runs):
            for second in runs[place + 1:]:
                if second.start >= first.end:
                    break
                if second.task_id != first.task_id:
                    found |= {first.number, second.number}
    return found


def agent_time(spans: Iterable[WorkSpan]) -> list[dict[str, Any]]:
    """Time across cards: each session is a union of its intervals, the Broker adds what no session of the agent covers."""
    grouped: dict[str, dict[str | None, list[Span]]] = defaultdict(lambda: defaultdict(list))
    for span in spans:
        grouped[span.agent][span.session].append((span.start, span.end))
    rows = []
    for agent, found in sorted(grouped.items()):
        broker = union(found.pop(None, []))
        reported = union(piece for own in found.values() for piece in own)
        spent = sum((total(own) for own in found.values()), timedelta()) + total(without(broker, reported))
        rows.append({"agent": agent, "seconds": round(spent.total_seconds())})
    return rows
