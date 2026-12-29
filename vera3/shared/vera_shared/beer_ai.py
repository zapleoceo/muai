"""The weekly edition of BEER AI: dates, caption rule and names of its post, the same on both sides of the Hub."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from vera_shared.telegram_text import hidden_links, utf16_len

ICT = ZoneInfo("Asia/Ho_Chi_Minh")
WEEK = timedelta(weeks=1)
POST_KIND = "editor_post"  # the saved post in console_studio_items
OWNER, CHANNEL = "owner", "@aibeernhatrang"
CAPTION = (700, 1024)  # visible UTF-16 units, the upper bound is Telegram's
SOURCE_UNITS = 3500  # with the addresses of hidden links, as the Hub accepts
_OPEN_ADDRESS = re.compile(r"https?://|www\.|\]\(", re.I)


def edition_end(moment: datetime) -> datetime:
    """The latest Saturday 11:00 ICT at `moment`, the planned time of the edition."""
    local = moment.astimezone(ICT)
    end = local.replace(hour=11, minute=0, second=0, microsecond=0)
    end -= timedelta(days=(end.weekday() - 5) % 7)
    return end if end <= local else end - WEEK


def edition_of(moment: datetime) -> str:
    return edition_end(moment).date().isoformat()


def in_posting_window(moment: datetime) -> bool:
    """The Saturday the current edition closes, from 11:00 to midnight ICT: the owner allowed no other time."""
    return moment.astimezone(ICT).date() == edition_end(moment).date()


def post_request_id(edition: str, chat_id: int) -> str:
    return f"beer-ai:{edition}:{chat_id}"


def post_key(edition: str, target: str) -> str:
    return f"{edition}:{target}"


def photo_name(edition: str) -> str:
    return f"beer-ai-{edition}.jpg"


def caption_problem(caption: str) -> str | None:
    """Why this caption cannot be posted, or None."""
    text, links = hidden_links(caption)
    if not CAPTION[0] <= utf16_len(text) <= CAPTION[1] or utf16_len(caption) > SOURCE_UNITS:
        return (f"Подпись должна занимать от {CAPTION[0]} до {CAPTION[1]} знаков UTF-16 без адресов, "
                f"сейчас {utf16_len(text)}")
    if not links or _OPEN_ADDRESS.search(text):
        return "Спрячьте каждую ссылку под словами в виде [текст](https://адрес)"
    return None
