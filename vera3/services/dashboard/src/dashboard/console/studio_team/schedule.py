"""Calendar calculations shared by Studio plans and department duties."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, tzinfo

from croniter import croniter
from vera_shared.db.studio_state import TZ, Row
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard.console.studio_team import state as st

CALENDAR = ("hourly", "daily", "workdays", "weekly")
TIME_KINDS = (*CALENDAR, "interval", "cron")
FIELDS = ("time", "weekday", "interval_minutes", "cron", "tz")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_CRON = re.compile(
    r"(?:[0-9*/,\-]+ ){3}(?:[0-9*/,\-]|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)+ "
    r"(?:[0-9*/,\-]|sun|mon|tue|wed|thu|fri|sat)+", re.I)


def _zone(name: str | None) -> tzinfo:
    try:
        return ZoneInfo(name) if name else TZ
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Укажите часовой пояс IANA, например Asia/Ho_Chi_Minh") from exc


def _calendar(kind: str, rule: Row, local: datetime) -> datetime:
    hour, minute = map(int, rule["time"].split(":"))
    when = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if kind == "hourly":
        when = when.replace(hour=local.hour)
        return when + timedelta(hours=1) if when <= local else when
    while (when <= local or kind == "workdays" and when.weekday() >= 5
           or kind == "weekly" and when.weekday() != rule["weekday"]):
        when += timedelta(days=1)
    return when


def _next(rule: Row, now: datetime, zone: tzinfo) -> datetime:
    kind = rule["trigger"]
    if kind == "interval":
        step = timedelta(minutes=rule["interval_minutes"])
        return _EPOCH + ((now - _EPOCH) // step + 1) * step
    wall = now.astimezone(zone).replace(tzinfo=None)
    cron = croniter(rule["cron"], wall, max_years_between_matches=8) if kind == "cron" else None
    while True:
        when = cron.get_next(datetime) if cron else _calendar(kind, rule, wall)
        # A missing local minute has no run. A repeated minute uses its first occurrence.
        instant = when.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if instant > now and instant.astimezone(zone).replace(tzinfo=None) == when:
            return instant
        wall = when


def next_time(rule: Row, now: datetime | None = None) -> str | None:
    if not rule["enabled"] or rule["trigger"] == "manual":
        return None
    return _next(rule, now or datetime.now(UTC), _zone(rule.get("tz"))).isoformat(timespec="seconds")


async def admit_due(kind: str, now: str, admit: Callable[[Row, str], Awaitable[None]], *, source: str | None = None) -> None:
    """Admit a still-current slot and persist its result under the shared schedule lock."""
    def runnable(rule: Row) -> bool:
        due = rule.get("next")
        return (bool(rule.get("enabled")) and not rule.get("archived") and bool(due and due <= now)
                and (source is None or rule.get("source") == source))

    for found in await st.rows(kind):
        if not runnable(found):
            continue
        async with st.atomic():
            rule = await st.find(kind, found["id"])
            if rule is not None and runnable(rule) and rule["next"] == found["next"]:
                await admit(rule, now)


def prepare(rule: Row) -> str | None:
    """Check a saved rule even if it is disabled, and calculate its first slot."""
    kind = rule["trigger"]
    minutes, expression = rule.get("interval_minutes"), rule.get("cron")
    zone = _zone(rule.get("tz"))
    if (kind == "interval") != (minutes is not None) or (kind == "cron") != (expression is not None):
        raise ValueError("Укажите интервал или cron для выбранного вида расписания")
    if kind in CALENDAR and (not rule.get("time") or kind == "weekly" and rule.get("weekday") is None):
        raise ValueError("Укажите время и, для еженедельного запуска, день недели")
    if expression is not None:
        expression = " ".join(expression.split())
        if not _CRON.fullmatch(expression):
            raise ValueError("Cron должен содержать пять полей: минута, час, день, месяц, день недели")
        rule["cron"] = expression
    if kind == "manual":
        return None
    try:
        when = _next(rule, datetime.now(UTC), zone)
    except (OverflowError, ValueError) as exc:
        raise ValueError("Проверьте выражение cron и допустимые даты" if kind == "cron"
                         else "Интервал выходит за допустимый диапазон дат") from exc
    return when.isoformat(timespec="seconds") if rule["enabled"] else None
