"""Распознать в выводе CLI исчерпанный лимит подписки и время сброса.

Совпадение ищется только с начала строки и только в конце вывода: исполнитель может сам писать о
лимитах. Незнакомый текст, временное ограничение частоты и лимит контекста остаются сбоем. При
коде 0 строка должна быть единственной и состоять из ответа CLI целиком.

Подтверждено только одно: текст Codex («You’ve hit your usage limit … try again at Dec 23rd, 2026
10:40 AM.») сохранён с production AIbroker 18.12.2026, время местное и без пояса. НЕ ПРОВЕРЕНО живым
запуском: в какой поток, с какой приставкой и с каким кодом выхода его пишет `codex exec` без --json,
а также все формы Claude (взяты из тестов AIbroker, написанных по документации).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: Самый длинный лимит недельный. Более далёкая дата прочитана неверно.
MAX_AHEAD = timedelta(days=8)
#: Время без даты, которое сегодня уже прошло, относится к завтра, только если до него недалеко.
MAX_ROLL = timedelta(hours=12)
_LINES, _LINE_CHARS = 5, 500
_LIMIT = re.compile(
    r"(?:\[[^\]]{1,40}\]\s*)?(?:error:\s*)?"
    r"(?:you.{1,3}ve hit your (?:usage|session|weekly|daily|5-hour|opus|sonnet|haiku|fable) limit"
    # Без слова перед limit принимаем только конец строки, разделитель или время сброса.
    r"|you.{1,3}ve hit your limit(?=\s*(?:$|[.,;|\u00b7\u2219\u2022]|resets?\b|try again\b))"
    r"|(?:claude ai )?usage limit reached|(?:5-hour|weekly|session) limit reached)\b", re.I)
#: Из чего состоит остаток строки CLI: ссылка на докупку, пояс в скобках и время сброса.
_OFFER = re.compile(r"visit https://\S+ to purchase more credits or", re.I)
_ZONE = re.compile(r"\([^()]{1,64}\)")
_TOKEN = re.compile(r"[a-z]+|[^\sa-z]")
_TIME_WORDS = frozenset(
    "resets reset try again at in and am pm a p m d h t z st nd rd th day days hour hours hr hrs "
    "minute minutes min mins utc gmt jan feb mar apr may jun jul aug sep sept oct nov dec january "
    "february march april june july august september october november december mon tue wed thu fri "
    "sat sun monday tuesday wednesday thursday friday saturday sunday".split())
_TIME_SIGNS = frozenset("0123456789.,:;|+-/\u00b7\u2219\u2022\u2013\u2014")
_EPOCH = re.compile(r"\|\s*(\d{10})\b")
_ISO = re.compile(r"(?:resets?|try again)\s+(?:at\s+)?"
                  r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:?\d\d)?)", re.I)
_RELATIVE = re.compile(r"(?:resets?|try again)\s+in\s+([^.]{1,60})", re.I)
_PART = re.compile(r"(\d{1,3})\s*(d|h|m)(?:ays?|ours?|rs?|in(?:ute)?s?)?\b", re.I)
_CLOCK = re.compile(
    r"(?:resets?|try again)\s+(?:at\s+)?"
    r"(?:(?P<word>[a-z]{3,9})\.?,?\s+(?:(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{4}),?\s+)?)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d\d))?\s*(?P<half>[ap])\.?m\b\.?\s*(?:\((?P<zone>[^)]{1,64})\))?", re.I)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class SubscriptionLimit:
    """until — время сброса в секундах эпохи. None: CLI его не назвал или оно непонятно."""

    until: float | None = None


def find_limit(code: int, stdout: str, stderr: str, now: datetime) -> SubscriptionLimit | None:
    """now — время с поясом этой машины: CLI печатает местное время, часто без пояса."""
    for text in (stderr, stdout):
        lines = [line.strip()[:_LINE_CHARS] for line in text.splitlines() if line.strip()]
        if code == 0 and len(lines) != 1:
            continue  # при успехе это рассказ модели, а не отказ CLI
        for line in reversed(lines[-_LINES:]):
            if (found := _LIMIT.match(line)) and (code or _whole(line[found.end():])):
                return SubscriptionLimit(_reset(line, now))
    return None


def _whole(rest: str) -> bool:
    """После слов о лимите нет ничего, кроме ссылки CLI и времени сброса."""
    rest = _ZONE.sub(" ", _OFFER.sub(" ", rest)).lower()
    return all(token in _TIME_WORDS or token in _TIME_SIGNS for token in _TOKEN.findall(rest))


def _reset(line: str, now: datetime) -> float | None:
    try:
        at = _moment(line, now)
        return at.timestamp() if at is not None and now < at <= now + MAX_AHEAD else None
    except (ValueError, OverflowError, OSError):
        return None


def _moment(line: str, now: datetime) -> datetime | None:
    if found := _EPOCH.search(line):
        return datetime.fromtimestamp(int(found[1]), now.tzinfo)
    if found := _ISO.search(line):
        at = datetime.fromisoformat(found[1])
        return at if at.tzinfo else at.replace(tzinfo=now.tzinfo)
    if found := _RELATIVE.search(line):
        steps = {"d": 86_400, "h": 3600, "m": 60}
        seconds = sum(int(count) * steps[unit.lower()] for count, unit in _PART.findall(found[1]))
        return now + timedelta(seconds=seconds) if seconds else None
    return _clock(found, now) if (found := _CLOCK.search(line)) else None


def _local(now: datetime, zone: str | None) -> datetime:
    if zone is None:
        return now
    if zone.strip().upper() in ("UTC", "GMT"):
        return now.astimezone(UTC)
    try:
        return now.astimezone(ZoneInfo(zone.strip()))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return now  # в Windows нет базы поясов, а CLI называет пояс этой же машины


def _clock(found: re.Match[str], now: datetime) -> datetime | None:
    local = _local(now, found["zone"])
    if not 1 <= int(found["hour"]) <= 12:
        return None
    hour = int(found["hour"]) % 12 + (12 if found["half"].lower() == "p" else 0)
    at = local.replace(hour=hour, minute=int(found["min"] or 0), second=0, microsecond=0)
    word = (found["word"] or "")[:3].lower()
    if found["day"]:
        if word not in _MONTHS:
            return None
        year = int(found["year"] or local.year)
        at = at.replace(year=year, month=_MONTHS.index(word) + 1, day=int(found["day"]))
        return at.replace(year=year + 1) if at < local and not found["year"] else at
    if word:
        if word not in _WEEKDAYS:
            return None
        at += timedelta(days=(_WEEKDAYS.index(word) - local.weekday()) % 7)
        return at + timedelta(days=7) if at < local else at
    if at > local:
        return at
    at += timedelta(days=1)
    return at if at - local <= MAX_ROLL else None
