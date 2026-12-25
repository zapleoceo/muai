"""SQL of the Telegram catch-up: how far an account is covered and which messages are stored."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import func, select
from vera_shared.control import get_control, set_control
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

_MARK = "telegram_covered:"
_LAGGING = "telegram_lagging:"


async def load_mark(slot_id: str) -> datetime | None:
    """Every message before this moment is stored. Kept in the database, so a restored
    copy of it also restores the older mark and the lost stretch is read again."""
    try:
        return datetime.fromisoformat(await get_control(_MARK + slot_id))
    except ValueError:
        return None


async def save_mark(slot_id: str, at: datetime) -> None:
    await set_control(_MARK + slot_id, at.isoformat())


async def load_lagging(slot_id: str) -> dict[str, dict]:
    return json.loads(await get_control(_LAGGING + slot_id, "{}"))


async def save_lagging(slot_id: str, chats: dict[str, dict]) -> None:
    await set_control(_LAGGING + slot_id, json.dumps(chats))


async def last_saved_at(account: str, since: datetime, before: datetime) -> datetime | None:
    """The bounds keep it on the occurred_at index: without them a new account scanned the whole table."""
    async with get_session() as s:
        return await s.scalar(select(func.max(EventRow.occurred_at)).where(
            EventRow.source == "telegram",
            EventRow.occurred_at >= since, EventRow.occurred_at < before,
            func.coalesce(EventRow.account, "userbot") == account))


async def known_keys(keys: list[str]) -> set[str]:
    if not keys:
        return set()
    async with get_session() as s:
        return set(await s.scalars(select(EventRow.source_event_id).where(
            EventRow.source == "telegram", EventRow.source_event_id.in_(keys))))
