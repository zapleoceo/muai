"""Bucket the Office journal's visible events in the browser's time zone."""
from __future__ import annotations

from bisect import bisect_right
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

Period = Literal["24h", "7d", "30d"]
Bucket = dict[str, int | str]


def buckets(period: Period, tz: str, now: datetime) -> list[datetime]:
    try:
        zone = ZoneInfo(tz)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Неизвестный часовой пояс") from exc
    local = now.replace(tzinfo=UTC).astimezone(zone)
    if period == "24h":
        # Step on the UTC timeline so a repeated local hour has two distinct buckets.
        hour = now - timedelta(minutes=local.minute, seconds=local.second, microseconds=local.microsecond)
        return [hour + timedelta(hours=i) for i in range(-23, 2)]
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
