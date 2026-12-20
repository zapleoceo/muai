"""Resolve an original provider message only in the owner's Office room."""
from __future__ import annotations

import re

from sqlalchemy import String, cast, func, select, union
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_office_mail import OfficeMailItemRow as Mail
from vera_shared.inbox.source_link import source_link
from vera_shared.office.intake_common import office_room


async def task_original_link(db: AsyncSession, room: str, key: str, refs: list | None) -> str | None:
    """Return one unambiguous link, never a URL provided by the agent or by the original text."""
    if room != office_room():
        return None
    try:
        async with db.begin_nested():
            return await _original(db, key, refs)
    except (SQLAlchemyError, ValueError, TypeError):
        # An optional origin must not prevent delivery or invalidate the receipt transaction.
        return None


async def _original(db: AsyncSession, key: str, refs: list | None) -> str | None:
    canonical = re.fullmatch(r"vera-inbox-([1-9][0-9]{0,18})", key)
    candidates = {str(r.get("ref")) for r in refs or () if isinstance(r, dict) and r.get("kind") == "event"}
    if canonical:
        candidates.add(canonical[1])
    if db.get_bind().dialect.name == "sqlite":
        elems = func.json_each(Mail.task_ids).table_valued("value")
        linked = select(elems.c.value).where(elems.c.value == key).exists()
    else:
        linked = cast(Mail.task_ids, JSONB).contains([key])
    ids = await db.scalars(union(
        select(Inbox.source_ref).where(Inbox.source_kind == "event", Inbox.task_id == key),
        select(cast(Mail.event_id, String)).where(linked, Mail.event_id.is_not(None)),
    ).limit(2))
    candidates.update(ids)
    if len(candidates) != 1:
        return None
    ref = candidates.pop()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", ref) or int(ref) >= 2**63:
        return None
    other = select(Inbox.id).where(Inbox.source_kind == "event", Inbox.source_ref == ref,
                                   Inbox.task_id.is_not(None), Inbox.task_id != key).exists()
    event = await db.scalar(select(EventRow).options(load_only(
        EventRow.source, EventRow.source_event_id, EventRow.account, EventRow.metadata_,
        EventRow.triage_status)).where(EventRow.id == int(ref), ~other))
    return source_link(event) if event is not None else None
