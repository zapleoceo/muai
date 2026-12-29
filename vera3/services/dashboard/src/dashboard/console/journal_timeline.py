"""Bucket the Office journal's visible events in the browser's time zone."""
from __future__ import annotations

from bisect import bisect_right
from datetime import UTC, datetime, time, timedelta
from typing import Literal

from fastapi import HTTPException
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Period = Literal["24h", "7d", "30d"]
Bucket = dict[str, int | str]


def _hours(now: datetime, zone: ZoneInfo) -> list[datetime]:
    start = now - timedelta(hours=24)
    first_day = start.replace(tzinfo=UTC).astimezone(zone).date()
    last_day = now.replace(tzinfo=UTC).astimezone(zone).date()
    edges = set()
    for day in range((last_day - first_day).days + 1):
        date = first_day + timedelta(days=day)
        for hour in range(24):
            local = datetime.combine(date, time(hour))
            for fold in (0, 1):
                instant = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
                edge = instant.replace(tzinfo=None)
                if start < edge < now and instant.astimezone(zone).replace(tzinfo=None) == local:
                    edges.add(edge)
    # The source query accepts a record at exactly now; half-open bucket filters must do likewise.
    return [start, *sorted(edges), now + timedelta(microseconds=1)]


def buckets(period: Period, tz: str, now: datetime) -> list[datetime]:
    try:
        zone = ZoneInfo(tz)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Неизвестный часовой пояс") from exc
    if period == "24h":
        return _hours(now, zone)
    local = now.replace(tzinfo=UTC).astimezone(zone)
    days = 7 if period == "7d" else 30
    return [datetime.combine(local.date() + timedelta(days=i), time.min, zone).astimezone(UTC).replace(tzinfo=None)
            for i in range(1 - days, 2)]


def empty(edges: list[datetime]) -> list[Bucket]:
    return [{"from_at": start.replace(tzinfo=UTC).isoformat(), "until_at": end.replace(tzinfo=UTC).isoformat(),
             "actions": 0, "confirmed": 0, "problems": 0}
            for start, end in zip(edges, edges[1:], strict=False)]


def add(counts: list[Bucket], edges: list[datetime], at: datetime, status: str) -> None:
    bucket = counts[bisect_right(edges, at) - 1]
    bucket[status] = int(bucket[status]) + 1
