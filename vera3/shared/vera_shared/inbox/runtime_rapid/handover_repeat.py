"""Reuse a confirmed inbox case without loading dispatch or mail processing."""
from __future__ import annotations

import re
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.runtime_rapid import case_links, handover_card, owner_reply
from vera_shared.ingest.envelope import parse_content
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

REPEAT_WINDOW = timedelta(days=3)
REPEAT_CARDS = 50


def text(row: Row) -> str:
    """A digest of the words. Empty for a bare attachment: two photos are not a repeat."""
    words = " ".join(parse_content(row.get("content")).body.split())
    return sha256(words.encode()).hexdigest() if re.sub(r"\[[^\]]*\]", "", words).strip() else ""


async def open_repeat(
    db: AsyncSession, row: Row, *, limit: int = REPEAT_CARDS,
    window: timedelta = REPEAT_WINDOW,
) -> Task | None:
    """Lock a live card with identical words, a confirmed reply edge or the same owner answer in one scope."""
    words = text(row)
    if not words:
        return None
    own = f"vera-inbox-{row['id']}"
    reply = await owner_reply.find(db, row)
    owner_title = Task.title.startswith(handover_card._TITLES[handover_card.OWNER] + " · ")
    no_dept = Task.title.startswith(handover_card._TITLES[handover_card.NO_DEPARTMENT] + " · ")
    titles = or_(owner_title, no_dept) if row.get("source") == "gmail" else owner_title
    cards = await db.scalars(select(Task).where(
        Task.room == office_room(), Task.task_id.startswith("vera-inbox-"), Task.task_id != own,
        Task.status.in_(LIVE_STATUSES), titles,
        Task.created_at >= utc_naive_now() - window).order_by(Task.created_at.desc()).limit(limit))
    for card in list(cards):
        for ref in card.refs or []:
            ident = ref.get("ref") if isinstance(ref, dict) and ref.get("kind") == "event" else None
            event = await db.get(EventRow, int(ident)) if str(ident or "").isdigit() else None
            if event is None or event.source != row.get("source"):
                continue
            earlier = {"id": event.id, "source": event.source, "account": event.account,
                       "meta": event.metadata_ or {}, "content": event.content_text,
                       "triage": event.triage_metadata or {}}
            same = case_links.same_scope(earlier, row)
            if (event.id == reply or case_links.reply_link(earlier, row)
                    or same and card.title.startswith(handover_card._TITLES[handover_card.OWNER] + " · ")
                    and text(earlier) == words):
                locked = await db.get(Task, (card.room, card.task_id), with_for_update=True, populate_existing=True)
                if (locked is not None and locked.status in LIVE_STATUSES
                        and not await attestation_for(db, locked.room, locked.task_id)):
                    await link_repeat(db, locked, row)
                    if reply:
                        await handover_card.link_owner_reply(db, locked.room, locked.task_id, row["id"], reply,
                                                              source=row.get("source"))
                    return locked
    return None


async def link_copy(db: AsyncSession, row: Row, reply: int) -> str | None:
    """Only an exact, already verified owner sent event can join another mailbox's copy."""
    cards = await db.scalars(select(Task).where(
        Task.room == office_room(), Task.task_id.startswith("vera-inbox-"),
        Task.status.in_(LIVE_STATUSES), Task.created_at >= utc_naive_now() - REPEAT_WINDOW,
        or_(*(Task.title.startswith(handover_card._TITLES[kind] + " · ")
              for kind in (handover_card.OWNER, handover_card.NO_DEPARTMENT))),
    ).order_by(Task.created_at.desc()).limit(REPEAT_CARDS))
    matches = [card for card in cards if any(ref.get("kind") == "event" and str(ref.get("ref")) == str(reply)
                                           for ref in card.refs or [])]
    if len(matches) != 1:
        return None
    card = matches[0]
    locked = await db.get(Task, (card.room, card.task_id), with_for_update=True, populate_existing=True)
    if (locked and locked.status in LIVE_STATUSES
            and any(ref.get("kind") == "event" and str(ref.get("ref")) == str(reply) for ref in locked.refs or [])
            and not await attestation_for(db, locked.room, locked.task_id)):
        await link_repeat(db, locked, row)
        return locked.task_id
    return None


async def link_repeat(db: AsyncSession, task: Task, row: Row) -> None:
    """Preserve every source without replacing a coordinator's current instructions."""
    ident = str(row["id"])
    if any(ref.get("kind") == "event" and str(ref.get("ref")) == ident for ref in task.refs or []):
        return
    task.refs = [*(task.refs or []), {"kind": "event", "ref": ident}]
    await record_event(
        db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent="office_dashboard",
        source_kind="service", text="Контекст темы дополнен",
        data={"event_id": row["id"]},
    )

