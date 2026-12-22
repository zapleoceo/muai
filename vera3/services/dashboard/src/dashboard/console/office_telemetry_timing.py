"""Проверяемые интервалы и корзины: строим только то, для чего есть отметки."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.timeutil import parse_iso_naive

STARTS = ("claimed", "rebind", "handoff_accept")
ENDS = ("released", "done", "cancelled", "lease_expired", "recovered")
BOUNDARIES = (*STARTS, *ENDS)
WINDOWS = {"24h": (1, 1), "7d": (7, 6), "30d": (30, 24)}
_NAME = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 _.-]{0,62}")


def at_iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat(timespec="milliseconds")


def agent_label(actor: str | None) -> str:
    if not actor or not _NAME.fullmatch(actor):
        return "Автор не зафиксирован"
    return {
        "dot": "DOT",
        "codex": "Codex",
        "claude": "Claude",
        "claude-duet": "Claude Duet",
        "vera": "Вера",
    }.get(actor.casefold(), actor)


def event_buckets(
    observations: Iterable[tuple[datetime, str]],
    start: datetime,
    now: datetime,
    hours: int,
) -> list[dict[str, Any]]:
    step = timedelta(hours=hours)
    pieces: dict[int, Counter[str]] = {}
    for at, kind in observations:
        if start <= at <= now:
            index = (min(at, now - timedelta(microseconds=1)) - start) // step
            pieces.setdefault(index, Counter())[kind] += 1
    return [
        {
            "at": at_iso(start + step * index),
            "until": at_iso(min(now, start + step * (index + 1))),
            "counts": dict(counts),
        }
        for index, counts in sorted(pieces.items())
    ]


def _expiry(event: Any, task: Any, now: datetime) -> datetime | None:
    raw = event.expires
    if raw:
        try:
            value = parse_iso_naive(raw)
        except (ValueError, TypeError):
            return None
        return value if value <= min(event.at, now) else None
    if task and task.fence == event.fence and task.until and task.until <= event.at:
        return task.until
    return None


def lease_spans(
    events: Iterable[Any], holders: dict[str, Any], *, start: datetime, now: datetime
) -> tuple[list[dict[str, Any]], int]:
    """No heartbeat, plan or watchdog detection time is used as a lease endpoint."""
    held: dict[str, Any] = {}
    spans: list[dict[str, Any]] = []
    gaps = 0

    def finish(claim: Any, end: datetime | None, reason: str) -> None:
        nonlocal gaps
        if not end or end < claim.at:
            gaps += 1
        elif end > start and claim.at < now and end > claim.at:
            spans.append(
                {
                    "agent": agent_label(claim.agent),
                    "start": at_iso(claim.at),
                    "end": at_iso(min(now, end)),
                    "end_kind": reason,
                }
            )

    for event in events:
        if event.at > now or event.kind not in BOUNDARIES:
            continue
        old = held.get(event.task_id)
        current = holders.get(event.task_id)
        if event.kind in STARTS:
            if old and old.fence == event.fence:
                continue  # duplicate journal start, not a second lease
            if old:
                end = (
                    event.at
                    if event.kind == "rebind"
                    and (old.fence is not None and event.fence == old.fence + 1)
                    else None
                )
                finish(old, end, event.kind)
            if event.agent and event.fence is not None:
                held[event.task_id] = event
            else:
                held.pop(event.task_id, None)
                gaps += 1
        elif old and (
            old.fence == event.fence
            or (event.kind == "recovered" and event.fence == old.fence + 1)
        ):
            held.pop(event.task_id)
            end = (
                event.at
                if event.kind in {"done", "released", "cancelled"}
                else _expiry(event, current, now)
            )
            finish(old, end, event.kind)
        elif event.at >= start:
            gaps += 1

    for task_id, claim in held.items():
        current = holders.get(task_id)
        if (
            current
            and current.fence == claim.fence
            and current.holder == claim.agent
            and current.until
        ):
            finish(
                claim,
                min(current.until, now),
                "observed" if current.until > now else "lease_expired",
            )
        else:
            finish(claim, None, "missing")
    return sorted(spans, key=lambda row: (row["agent"], row["start"], row["end"])), gaps
