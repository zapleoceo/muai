"""SQL of the Telegram catch-up: how far an account is covered and which messages are stored."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from vera_shared.control import get_control, set_control
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

_MARK = "telegram_covered:"


async def load_mark(slot_id: str) -> datetime | None:
    """Every message before this moment is stored. Kept in the database, so a restored
    copy of it also restores the older mark and the lost stretch is read again."""
    try:
        return datetime.fromisoformat(await get_control(_MARK + slot_id))
    except ValueError:
        return None


async def save_mark(slot_id: str, at: datetime) -> None:
    await set_control(_MARK + slot_id, at.isoformat())


async def last_saved_at(account: str) -> datetime | None:
    async with get_session() as s:
        return await s.scalar(select(func.max(EventRow.occurred_at)).where(
            EventRow.source == "telegram",
            func.coalesce(EventRow.account, "userbot") == account))


async def known_keys(keys: list[str]) -> set[str]:
    if not keys:
        return set()
    async with get_session() as s:
        return set(await s.scalars(select(EventRow.source_event_id).where(
            EventRow.source == "telegram", EventRow.source_event_id.in_(keys))))
