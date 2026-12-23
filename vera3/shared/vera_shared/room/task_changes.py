"""Read-only task journal feed, with a separate checkpoint per room and client."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.privacy import visible


async def _writer_pending(db: AsyncSession) -> bool:
    if db.get_bind().dialect.name != "postgresql":
        return False
    # BIGSERIAL IDs are allocated before commit. After observing the upper bound,
    # let earlier INSERTs finish before reading that range in a fresh RC snapshot.
    return bool(await db.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_locks
            WHERE locktype = 'relation' AND relation = 'room_task_events'::regclass
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND mode = 'RowExclusiveLock' AND granted
        )
    """)))


async def page(*, room: str, after_id: int | None, limit: int) -> dict[str, Any]:
    if not 1 <= limit <= 200 or (after_id is not None and not 0 <= after_id < 2**63):
        raise ValueError("invalid task feed cursor or page size")
    result = {"room": room, "changes": [], "next_after_id": after_id,
              "has_more": False, "retry": False}
    async with get_session() as db:
        if db.get_bind().dialect.name == "postgresql":
            await db.connection(execution_options={"isolation_level": "READ COMMITTED"})
        newer = (Event.room == room, Event.id > (after_id or 0))
        high = await db.scalar(select(func.max(Event.id)).where(*newer))
        if high is None:
            return {**result, "next_after_id": after_id or 0}
        if await _writer_pending(db):
            return {**result, "retry": True}
        if after_id is None:
            return {**result, "next_after_id": high}
        meaningful = or_(Event.kind != "heartbeat",
                         Event.data["metadata_changed"].as_boolean().is_(True))
        query = (select(Event.task_id, Event.id, Event.kind)
                 .where(*newer, Event.id <= high, meaningful,
                        visible(Event.room, Event.task_id))
                 .order_by(Event.id).limit(limit + 1))
        rows = (await db.execute(query)).all()
    more = len(rows) > limit
    changes = [{"task_id": row.task_id, "revision": row.id,
                "kind": "metadata_updated" if row.kind == "heartbeat" else row.kind}
               for row in rows[:limit]]
    return {**result, "changes": changes, "has_more": more,
            "next_after_id": rows[limit - 1].id if more else high}
