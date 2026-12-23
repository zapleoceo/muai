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
    """`end` is None when no record confirms it; `running` only when the stored state says so."""

    agent: str
    source: str
    start: datetime
    end: datetime | None = None
    running: bool = False


@dataclass
class _Interval:
    start: datetime
    end: datetime
    running: bool
    sources: set[str] = field(default_factory=set)


def broker_runs(
    marks: Iterable[Any], holders: dict[str, Any], now: datetime
) -> tuple[list[WorkRun], int]:
    """Runs of the Office broker executor and the number of ends that have no recorded start."""
    grouped: dict[tuple[str, int], list[Any]] = defaultdict(list)
    for mark in marks:
        grouped[(mark.task_id, mark.run_id)].append(mark)
    runs, headless = [], 0
    for (task_id, _), rows in grouped.items():
        started = [m for m in rows if m.state == "started"]
        settled = [m for m in rows if m.state == "settled"]
        if not started:
            headless += 1
            continue
        first, last = started[0], started[-1]
        # A later holder settles an adopted run when it finds it, not when the run ended.
        end = settled[0].at if settled and len({m.fence for m in rows}) == 1 else None
        task = holders.get(task_id)
        running = bool(
            not settled
            and task
            and task.holder == last.agent
            and task.fence == last.fence
            and task.until
            and task.until > now
        )
        runs.append(WorkRun(first.agent, "office_broker", first.at, end, running))
    return runs, headless


def _merge(intervals: list[_Interval]) -> list[_Interval]:
    merged: list[_Interval] = []
    for item in sorted(intervals, key=lambda i: (i.start, i.end)):
        tail = merged[-1] if merged else None
        if tail and item.start <= tail.end:
            tail.end = max(tail.end, item.end)
            tail.running |= item.running
            tail.sources |= item.sources
        else:
            merged.append(item)
    return merged


def _agent_row(agent: str, runs: list[WorkRun], start: datetime, now: datetime) -> dict | None:
    known, unknown, short = [], [], 0
    for run in runs:
        end = now if run.running else run.end
        if run.start > now:
            continue
        if end is None or end < run.start:
            if run.start >= start:  # an older open run may have ended before this period
                unknown.append(run)
        elif end >= start:
            interval = _Interval(run.start, min(now, end), run.running, {run.source})
            known.append(interval)
            short += interval.end - interval.start < SHORT
    if not known and not unknown:
        return None
    # `_merge` extends its items in place: the sources are collected before it.
    sources = {s for i in known for s in i.sources} | {r.source for r in unknown}
    merged, count = _merge(known), len(known)
    spans = [
        {"start": at_iso(i.start), "end": at_iso(i.end),
         "state": "running" if i.running else "confirmed", "sources": sorted(i.sources)}
        for i in merged if i.running or i.end - i.start >= SHORT
    ]
    spans += [{"start": at_iso(r.start), "end": None, "state": "unknown", "sources": [r.source]}
              for r in unknown]
    busy = sum((i.end - max(start, i.start) for i in merged), timedelta())
    return {
        "agent": agent,
        "busy_ms": round(busy.total_seconds() * 1000) if count else None,
        "runs": count,
        "short": short,
        "unknown": len(unknown),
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
