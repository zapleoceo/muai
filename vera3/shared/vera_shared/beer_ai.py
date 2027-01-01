"""BEER AI schedule, edition identity and delivery windows shared by both sides of the Hub."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from vera_shared import flags
from vera_shared.telegram_text import hidden_links, utf16_len

ICT = ZoneInfo("Asia/Ho_Chi_Minh")
DAY, WEEK = timedelta(days=1), timedelta(weeks=1)
Cadence = Literal["weekly", "daily"]
PLAN = "beer-ai-weekly"  # retain the existing plan identity and history
DAILY_FLAG = "BEER_AI_DAILY_EDITION"
DAY_SEND_KIND = "editor_day_send"
POST_KIND = "editor_post"  # the saved post in console_studio_items
OWNER, CHANNEL = "owner", "@aibeernhatrang"
CAPTION_LIMIT = 1024  # visible UTF-16 units, Telegram's; the owner set no lower bound
SOURCE_UNITS = 3500  # with the addresses of hidden links, as the Hub accepts
_OPEN_ADDRESS = re.compile(r"https?://|www\.|\]\(", re.I)
_CYRILLIC_AI = re.compile(r"\b\u0418\u0418\b")
_EMPTY_LABELS = {"", "здесь", "тут", "ссылка", "сюда", "подробнее", "here", "click here", "link"}


def cadence() -> Cadence:
    """Default off preserves the weekly installation until both services and the plan are switched."""
    return "daily" if flags.on(DAILY_FLAG) else "weekly"


def _local(moment: datetime) -> datetime:
    return moment.replace(tzinfo=moment.tzinfo or UTC).astimezone(ICT)


def edition_end(moment: datetime, period: Cadence = "weekly") -> datetime:
    """Latest planned 11:00 ICT slot, Saturday for the legacy weekly edition."""
    local = _local(moment)
    end = local.replace(hour=11, minute=0, second=0, microsecond=0)
    if period == "daily":
        return end if end <= local else end - DAY
    end -= timedelta(days=(end.weekday() - 5) % 7)
    return end if end <= local else end - WEEK


def edition_of(moment: datetime, period: Cadence = "weekly") -> str:
    return edition_end(moment, period).date().isoformat()


def edition_span(period: Cadence) -> timedelta:
    return DAY if period == "daily" else WEEK


def in_posting_window(moment: datetime, period: Cadence = "weekly") -> bool:
    """Legacy Saturday 11–24, or the current daily slot's 24 hours."""
    return period == "daily" or _local(moment).date() == edition_end(moment, period).date()


def current_edition(edition: str, stored_period: str, moment: datetime) -> bool:
    """A cadence switch never revives an old row (legacy rows have weekly cadence)."""
    now_period = cadence()
    return stored_period == now_period and edition == edition_of(moment, now_period)


def publication_day(moment: datetime) -> str:
    """Actual civil date in ICT, separate from the edition's planned date."""
    return _local(moment).date().isoformat()


def post_request_id(edition: str, chat_id: int) -> str:
    return f"beer-ai:{edition}:{chat_id}"


def post_key(edition: str, target: str) -> str:
    return f"{edition}:{target}"


def photo_name(edition: str) -> str:
    return f"beer-ai-{edition}.jpg"


def visible_problem(text: str) -> str | None:
    if _CYRILLIC_AI.search(text):
        return "Напишите AI латиницей"
    if _OPEN_ADDRESS.search(text):
        return "Уберите адреса из видимого текста"
    return None


def caption_problem(caption: str) -> str | None:
    """Why this caption cannot be posted, or None."""
    text, links = hidden_links(caption)
    if utf16_len(text) > CAPTION_LIMIT or utf16_len(caption) > SOURCE_UNITS:
        return (f"Подпись должна занимать не больше {CAPTION_LIMIT} знаков UTF-16 без адресов, "
                f"сейчас {utf16_len(text)}")
    if not links:
        return "Привяжите ссылку к названию источника или события"
    visible = text.encode("utf-16-le", "surrogatepass")
    for start, length, _ in links:
        label = visible[2 * start:2 * (start + length)].decode("utf-16-le", "surrogatepass")
        if label.strip().casefold() in _EMPTY_LABELS or not any(ch.isalnum() for ch in label):
            return "Назовите в ссылке источник или событие"
    return visible_problem(text)
