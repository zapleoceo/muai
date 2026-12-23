"""Время работы: только запуски с записанным началом и концом. Аренда и отметки связи сюда не входят."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from dashboard.console.office_telemetry_timing import at_iso

SHORT = timedelta(seconds=1)


@dataclass(frozen=True)
class WorkRun:
    """`end` is None when no record confirms it; `seen` is the last stored sign of life of this very run."""

    agent: str
    source: str
    start: datetime
    end: datetime | None = None
    seen: datetime | None = None


@dataclass
class _Interval:
    start: datetime
    end: datetime
    open: bool  # the end is the last observation, not a recorded end
    sources: set[str] = field(default_factory=set)


def broker_runs(
    marks: Iterable[Any], signs: dict[tuple[str, int, str], datetime]
) -> tuple[list[WorkRun], int]:
    """Runs of the Office broker executor and the number of ends that have no recorded start.

    A live lease proves nothing about the run. `signs` holds the last broker event journalled per
    task, fence and agent; it belongs to a run only if no other run was started under that fence."""
    grouped: dict[tuple[str, int], list[Any]] = defaultdict(list)
    placed: dict[tuple[str, int], set[int]] = defaultdict(set)
    for mark in marks:
        grouped[(mark.task_id, mark.run_id)].append(mark)
        if mark.state == "started":
            placed[(mark.task_id, mark.fence)].add(mark.run_id)
    runs, headless = [], 0
    for (task_id, _), rows in grouped.items():
        started = [m for m in rows if m.state == "started"]
        settled = [m for m in rows if m.state == "settled"]
        if not started:
            headless += 1
            continue
        first = started[0]
        # A later holder settles an adopted run when it finds it, not when the run ended.
        end = settled[0].at if settled and len({m.fence for m in rows}) == 1 else None
        alone = len(placed[(task_id, first.fence)]) == 1
        seen = signs.get((task_id, first.fence, first.agent)) if alone and end is None else None
        runs.append(WorkRun(first.agent, "office_broker", first.at, end, seen))
    return runs, headless


def _merge(intervals: list[_Interval]) -> list[_Interval]:
    merged: list[_Interval] = []
    for item in sorted(intervals, key=lambda i: (i.start, i.end)):
        tail = merged[-1] if merged else None
        if tail and item.start <= tail.end:
            if item.end >= tail.end:
                tail.open = item.open and (tail.open or item.end > tail.end)
                tail.end = item.end
            tail.sources |= item.sources
        else:
            merged.append(item)
    return merged


def _agent_row(agent: str, runs: list[WorkRun], start: datetime, now: datetime) -> dict | None:
    known, unknown, endless, short = [], [], 0, 0
    for run in runs:
        if run.start > now:
            continue
        closed = run.end is not None and run.end >= run.start
        end = run.end if closed else run.seen
        if end is None or end <= run.start and not closed:
            if run.start >= start:  # an older open run may have ended before this period
                unknown.append(run)
                endless += 1
        elif end >= start:
            endless += not closed
            interval = _Interval(run.start, min(now, end), not closed, {run.source})
            known.append(interval)
            short += interval.end - interval.start < SHORT
    if not known and not unknown:
        return None
    # `_merge` extends its items in place: the sources are collected before it.
    sources = {s for i in known for s in i.sources} | {r.source for r in unknown}
    merged, count = _merge(known), len(known)
    spans = [
        {"start": at_iso(i.start), "end": at_iso(i.end),
         "state": "observed" if i.open else "confirmed", "sources": sorted(i.sources)}
        for i in merged if i.open or i.end - i.start >= SHORT
    ]
    spans += [{"start": at_iso(r.start), "end": None, "state": "unknown", "sources": [r.source]}
              for r in unknown]
    busy = sum((i.end - max(start, i.start) for i in merged), timedelta())
    return {
        "agent": agent,
        "busy_ms": round(busy.total_seconds() * 1000) if count else None,
        "runs": count + len(unknown),
        "short": short,
        "unknown": endless,
        "sources": sorted(sources),
        "spans": sorted(spans, key=lambda s: s["start"]),
    }


def work_rows(runs: Iterable[WorkRun], start: datetime, now: datetime) -> list[dict[str, Any]]:
    """One row per agent. Overlapping runs are counted once, an unknown end adds nothing."""
    by_agent: dict[str, list[WorkRun]] = defaultdict(list)
    for run in runs:
        by_agent[run.agent].append(run)
    rows = (_agent_row(agent, found, start, now) for agent, found in sorted(by_agent.items()))
    return [row for row in rows if row]
