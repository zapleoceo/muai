"""Normalize live userbot rows. Each batch is a transaction. Never merge existing events."""

from __future__ import annotations

from collections import Counter

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.telegram_peer import marked_chat_id


def _target(sid: str, meta: dict) -> tuple[int, str] | str:
    raw, msg = meta.get("chat_id"), meta.get("msg_id")
    if not isinstance(raw, int) or isinstance(raw, bool) or raw == 0:
        return "unknown"
    if raw < 0:
        return "marked"
    marked = marked_chat_id(meta)
    if marked is None:
        return "unknown"
    if marked == raw:
        return "private"
    if not isinstance(msg, int) or isinstance(msg, bool) or msg <= 0 or sid != f"tg:{raw}:{msg}":
        return "inconsistent"
    return marked, f"tg:{marked}:{msg}"


async def normalize(*, write: bool = False, batch: int = 500) -> Counter[str]:
    """Only unambiguous records are eligible. Restart from the beginning after an error."""
    if batch <= 0:
        raise ValueError("batch must be positive")
    source = EventRow.source == "telegram"
    account = EventRow.account == "userbot"
    async with get_session() as db:
        ceiling = await db.scalar(select(func.max(EventRow.id)).where(source, account))
    counts: Counter[str] = Counter()
    cursor = 0
    while cursor < (ceiling or 0):
        async with get_session() as db:
            stmt = (
                select(EventRow.id, EventRow.source_event_id, EventRow.metadata_)
                .where(source, account, EventRow.id > cursor, EventRow.id <= ceiling)
                .order_by(EventRow.id)
                .limit(batch)
            )
            if write:
                stmt = stmt.with_for_update()
            rows = (await db.execute(stmt)).all()
            if not rows:
                break
            pending = []
            for eid, sid, meta in rows:
                cursor = eid
                target = _target(sid, meta if isinstance(meta, dict) else {})
                if isinstance(target, str):
                    counts[target] += 1
                    continue
                marked, key = target
                pending.append((eid, sid, meta, marked, key))
            if not pending:
                continue
            existing = set(
                await db.scalars(
                    select(EventRow.source_event_id).where(
                        source, EventRow.source_event_id.in_([p[-1] for p in pending])
                    )
                )
            )
            for eid, sid, meta, marked, key in pending:
                if key in existing:
                    # Existing backfill may carry different attachments or graph links.
                    counts["conflict"] += 1
                    continue
                if write:
                    result = await db.execute(
                        EventRow.__table__.update()
                        .where(EventRow.id == eid, EventRow.source_event_id == sid)
                        .values(source_event_id=key, metadata={**meta, "chat_id": marked})
                    )
                    if result.rowcount != 1:
                        raise RuntimeError("event changed during migration")
                counts["updated" if write else "would_update"] += 1
    return counts
