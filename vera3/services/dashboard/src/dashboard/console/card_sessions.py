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
    """Agents with a session that took the card and did not report every run of its own to the end."""
    ended: dict[tuple[str, str], bool] = {}
    for run in runs:
        key = agent_label(run.agent), run.instance
        ended[key] = ended.get(key, True) and run.end is not None
    took = {(agent_label(e.agent), e.taker or "") for e in events if e.kind in STARTS and e.agent}
    unreported = {agent for agent, instance in took if agent not in brokers and (agent, instance) not in ended}
    return sorted(unreported | {agent for (agent, _), closed in ended.items() if not closed})


def dated(receipts: Iterable[Receipt], runs: Iterable[SessionRun]) -> list[Receipt]:
    """Tokens belong to the stage in which the run began, like its time, not to the moment of the report."""
    starts = {key: run.start for run in runs for key in run.keys}
    return [replace(receipt, at=starts.get(receipt.key, receipt.at)) for receipt in receipts]


def without_tokens(runs: Iterable[SessionRun], receipts: Iterable[Receipt]) -> int:
    kept = {receipt.key for receipt in receipts}
    return sum(run.end is not None and not (run.parts and kept.issuperset(run.keys)) for run in runs)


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
