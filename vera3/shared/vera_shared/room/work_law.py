"""The one law of actual time, for every screen: the card, plan and fact, the estimate, the Gantt and the usage.

A run with a recorded start and end is evidence of work. Its time is work even if the card waited, was blocked or
paused meanwhile: a card may wait for an outside event while its holder goes on. Waiting is what is left outside such
runs. An explicit pause during a run contradicts it: this time stays work and is named apart as a conflict."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

Span = tuple[datetime, datetime]


def union(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def total(spans: Iterable[Span]) -> timedelta:
    return sum((end - start for start, end in union(spans)), timedelta())


def clip(spans: Iterable[Span], start: datetime, end: datetime) -> list[Span]:
    return [(max(a, start), min(b, end)) for a, b in spans if a < end and b > start]


def without(spans: list[Span], taken: list[Span]) -> list[Span]:
    """The part of `spans` that `taken` does not cover. Both are merged and sorted."""
    free = []
    for start, end in spans:
        for left, right in taken:
            if right <= start or left >= end:
                continue
            if left > start:
                free.append((start, left))
            start = max(start, right)
        if end > start:
            free.append((start, end))
    return free


@dataclass(frozen=True)
class Split:
    """`work` and `stopped` never overlap. `conflict` is the part of `work` during which a stop was recorded."""

    work: list[Span]
    stopped: list[Span]
    conflict: list[Span]


def split(work: Iterable[Span], stops: Iterable[Span]) -> Split:
    work, stops = union(work), union(stops)
    stopped = without(stops, work)
    return Split(work, stopped, without(stops, stopped))
