"""Resolve a Telegram schedule instant before requesting owner approval."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-5][0-9]"
    r"(?::[0-5][0-9])?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


def schedule_utc(value: str, timezone: str | None = None, *, now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("clock_requires_offset")
    if not _TIMESTAMP.fullmatch(value):
        raise ValueError("invalid_schedule_timestamp")
    local = datetime.fromisoformat(value)
    if timezone is None:
        if local.tzinfo is None:
            raise ValueError("timezone_required")
        instant = local.astimezone(UTC)
    else:
        try:
            zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("unknown_timezone") from exc
        wall = local.replace(tzinfo=None)
        candidates = set()
        for fold in (0, 1):
            candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                candidates.add(candidate)
        if local.tzinfo is not None:
            candidates.intersection_update({local.astimezone(UTC)})
        if len(candidates) != 1:
            raise ValueError("clarify_local_time_or_offset")
        instant = candidates.pop()
    if instant <= now:
        raise ValueError("schedule_must_be_future")
    if instant - now < timedelta(seconds=10):
        raise ValueError("telegram_would_send_immediately")
    if instant.timestamp() >= 0x7FFFFFFE:
        raise ValueError("outside_telegram_schedule_range")
    return instant
