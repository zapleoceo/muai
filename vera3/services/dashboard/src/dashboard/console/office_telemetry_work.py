"""Время работы: только запуски с доказанным началом и концом. Аренда и отметки связи сюда не входят."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from dashboard.console.office_telemetry_timing import at_iso

SHORT = timedelta(seconds=1)


@dataclass(frozen=True)
class BrokerMark:
    """A `broker_run` line of the Office journal. `at` is Vera's clock, `work` the Broker's own."""

    task_id: str
    at: datetime
    agent: str
    fence: int
    state: str
    run_id: int
    work: tuple[tuple[datetime, datetime], ...] = ()
    principal: str | None = None  # who submitted the run; `agent` only wrote this line down


@dataclass(frozen=True)
class WorkRun:
    """`work` holds the real boundaries. Without them a run has only the moments Vera wrote down itself:
    the submission (`start`), the result (`received`) or the last sign of life of this very run (`seen`)."""

    agent: str
    source: str
    start: datetime
    work: tuple[tuple[datetime, datetime], ...] = ()
    received: datetime | None = None
    seen: datetime | None = None
    stage: str | None = None  # named by the session itself, a Broker run has none
    session: str | None = None


@dataclass(frozen=True)
class ModelRequest:
    """The Broker returns how long the model worked, not when it began: a moment and a duration, no interval."""

    agent: str
    sent: datetime
    model_ms: int | None = None


@dataclass
class _Interval:
    start: datetime
    end: datetime
    sources: set[str]

    def span(self, state: str) -> dict[str, Any]:
        return {"start": at_iso(self.start), "end": at_iso(self.end), "state": state,
                "sources": sorted(self.sources)}


def broker_runs(
    marks: Iterable[BrokerMark], signs: dict[tuple[str, int, str], datetime]
) -> tuple[list[WorkRun], int]:
    """Runs of the Office broker executor and the number of ends that have no recorded start.

    A live lease proves nothing about the run. `signs` holds the last broker event journalled per
    task, fence and agent; it belongs to a run only if no other run was started under that fence."""
    grouped: dict[tuple[str, int], list[BrokerMark]] = defaultdict(list)
    placed: dict[tuple[str, int], set[int]] = defaultdict(set)
    for mark in marks:
        grouped[(mark.task_id, mark.run_id)].append(mark)
        if mark.state == "started":
            placed[(mark.task_id, mark.fence)].add(mark.run_id)
    runs, headless = [], 0
    for (task_id, _), rows in grouped.items():
        started = [m for m in rows if m.state == "started"]
        settled = [m for m in rows if m.state == "settled"]
        work = next((m.work for m in settled if m.work), ())
        owner = next((m.principal for m in rows if m.principal), started[0].agent if started else None)
        # Without the submitter the time is nobody's: `agent` of the result may be a later holder.
        if owner is None or not (started or work):
            headless += 1
            continue
        first = (started or settled)[0]
        # A later holder settles an adopted run when it finds it, not when its result arrived.
        received = settled[0].at if settled and len({m.fence for m in rows}) == 1 else None
        alone = len(placed[(task_id, first.fence)]) == 1
        seen = signs.get((task_id, first.fence, first.agent)) if alone else None
        runs.append(WorkRun(owner, "office_broker", first.at if started else work[0][0],
                            work, received, seen))
    return runs, headless


def _merge(runs: Iterable[tuple[datetime, datetime, str]]) -> list[_Interval]:
    merged: list[_Interval] = []
    for start, end, source in sorted(runs):
        tail = merged[-1] if merged else None
        if tail and start <= tail.end:
            tail.end = max(tail.end, end)
            tail.sources.add(source)
        else:
            merged.append(_Interval(start, end, {source}))
    return merged


def _total_ms(intervals: list[_Interval], start: datetime) -> int:
    total = sum((i.end - max(start, i.start) for i in intervals), timedelta())
    return round(total.total_seconds() * 1000)


def _mark(at: datetime, state: str, source: str, **extra: Any) -> dict[str, Any]:
    return {"start": at_iso(at), "end": None, "state": state, "sources": [source], **extra}


def _agent_row(agent: str, runs: list[WorkRun], requests: list[ModelRequest],
               start: datetime, now: datetime) -> dict[str, Any] | None:
    confirmed, waited, observed, unknown = [], [], [], []
    count = short = 0
    for run in runs:
        if run.work:
            parts = [(began, min(now, end), run.source) for began, end in run.work if began <= now and end >= start]
            confirmed += parts
            count += bool(parts)
            short += bool(parts) and sum((end - began for began, end, _ in parts), timedelta()) < SHORT
        elif run.start > now:
            continue
        elif run.received is not None and run.received >= run.start:
            if run.received >= start:
                waited.append((run.start, min(now, run.received), run.source))
        elif run.seen is not None and run.seen > run.start:
            if run.seen >= start:
                observed.append((run.start, min(now, run.seen), run.source))
        elif run.start >= start:  # an older open run may have ended before this period
            unknown.append(run)
    requests = [r for r in requests if start <= r.sent <= now]
    if not (confirmed or waited or observed or unknown or requests):
        return None
    busy = _merge(confirmed)
    busy_ms = _total_ms(busy, start)
    timed = [r.model_ms for r in requests if r.model_ms is not None]
    spans = [
        *(i.span("confirmed") for i in busy if i.end - i.start >= SHORT),
        *(i.span("waited") for i in _merge(waited)),
        *(i.span("observed") for i in _merge(observed)),
        *(_mark(r.start, "unknown", r.source) for r in unknown),
        *(_mark(r.sent, "sent", "department", model_ms=r.model_ms) for r in requests),
    ]
    return {
        "agent": agent,
        "busy_ms": busy_ms if confirmed else None,
        # From the submission to the received result, the queue included: never a part of the busy time.
        "waited_ms": _total_ms(_merge(waited), start) if waited else None,
        # Only what the confirmed time does not already cover; idle time inside is possible.
        "observed_ms": _total_ms(_merge([*confirmed, *observed]), start) - busy_ms if observed else None,
        "runs": count + len(waited) + len(observed) + len(unknown),
        "short": short,
        "unknown": len(waited) + len(observed) + len(unknown),
        # Parallel requests are summed: their real overlap is not recorded.
        "model_ms": sum(timed) if timed else None,
        "requests": len(requests),
        "untimed": len(requests) - len(timed),
        "sources": sorted({r[2] for r in [*confirmed, *waited, *observed]} | {r.source for r in unknown}
                          | ({"department"} if requests else set())),
        "spans": sorted(spans, key=lambda s: s["start"]),
    }


def work_rows(runs: Iterable[WorkRun], requests: Iterable[ModelRequest], start: datetime,
              now: datetime) -> list[dict[str, Any]]:
    """One row per agent. Overlapping runs are counted once, a run without real boundaries adds no busy time."""
    by_agent: dict[str, tuple[list[WorkRun], list[ModelRequest]]] = defaultdict(lambda: ([], []))
    for run in runs:
        by_agent[run.agent][0].append(run)
    for request in requests:
        by_agent[request.agent][1].append(request)
    rows = (_agent_row(agent, *found, start, now) for agent, found in sorted(by_agent.items()))
    return [row for row in rows if row]
