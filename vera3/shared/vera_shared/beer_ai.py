"""The weekly edition of BEER AI: its dates and the one request_id of a post, the same on both sides of the Hub."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ICT = ZoneInfo("Asia/Ho_Chi_Minh")
WEEK = timedelta(weeks=1)


def edition_end(moment: datetime) -> datetime:
    """The latest Saturday 11:00 ICT at `moment`, the planned time of the edition."""
    local = moment.astimezone(ICT)
    end = local.replace(hour=11, minute=0, second=0, microsecond=0)
    end -= timedelta(days=(end.weekday() - 5) % 7)
    return end if end <= local else end - WEEK


def edition_of(moment: datetime) -> str:
    return edition_end(moment).date().isoformat()


def post_request_id(edition: str, chat_id: int) -> str:
    return f"beer-ai:{edition}:{chat_id}"
