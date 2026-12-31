"""Resolve source references on demand. Never expose arbitrary refs or directed Room messages."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from sqlalchemy import String, cast, func, select, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_office_mail import OfficeMailItemRow as Mail
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_voice import VoiceCommandRow as Voice
from vera_shared.inbox.media_source import display
from vera_shared.office.intake_common import office_room

from dashboard.console.inbox import ci_journal


def _link(value: str) -> bool:
    if not value.startswith("https://") or len(value) > 2048 or display(value) != value:
        return False
    if re.search(r"""[\s\\?#@<>"'\x00-\x1f]""", value):
        return False
    try:
        return bool(urlsplit(value).hostname)
    except ValueError:
        return False


def _refs(task: Task) -> tuple[list[str], list[str]]:
    events: dict[str, None] = {}
    links: dict[str, None] = {}
    match = re.fullmatch(r"vera-inbox-([1-9][0-9]{0,18})", task.task_id)
    if task.room == office_room() and match and int(match[1]) < 2**63:
        events[match[1]] = None
    for ref in task.refs or []:
        if not isinstance(ref, dict):
            continue
        value = str(ref.get("ref"))
        if ref.get("kind") == "event" and task.room == office_room():
            if re.fullmatch("[1-9][0-9]{0,18}", value) and int(value) < 2**63:
                events[value] = None
        elif ref.get("kind") == "url" and _link(value):
            links[value] = None
    return list(events), list(links)


def _mail_linked(db: AsyncSession, key: str):
    # Match a complete JSON array element, not a substring of the task ID.
    if db.get_bind().dialect.name == "sqlite":
        ids = func.json_each(Mail.task_ids).table_valued("value")
        return select(ids.c.value).where(ids.c.value == key).exists()
    return cast(Mail.task_ids, JSONB).contains([key])


async def _linked(db: AsyncSession, key: str) -> list[str]:
    rows = await db.scalars(union_all(
        select(Inbox.source_ref).where(Inbox.source_kind == "event", Inbox.task_id == key),
        select(cast(Voice.event_id, String)).where(Voice.task_id == key),
        select(cast(Mail.event_id, String)).where(_mail_linked(db, key))))
    return sorted({v for v in rows if v and re.fullmatch("[1-9][0-9]{0,18}", v)
                   and int(v) < 2**63}, key=int)


async def source_events(db: AsyncSession, task: Task) -> tuple[list[str], list[str]]:
    events, links = _refs(task)
    if task.room == office_room():
        events = list(dict.fromkeys([*events, *await _linked(db, task.task_id)]))
    return events, links


async def task_source(request: Request, room: str, task_id: str) -> dict:
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, "Источник недоступен")
    async with get_session() as db:
        task = await db.get(Task, (room, task_id))
        if not task:
            raise HTTPException(404, "Задача не найдена")
        events, links = await source_events(db, task)
        checks = []
        if room == office_room():
            rows = await db.scalars(select(Mail).where(
                Mail.kind == "ci", _mail_linked(db, task_id),
            ).order_by(Mail.created_at.desc(), Mail.key).limit(20))
            checks = [ci_journal.entry(row) for row in rows]
        # Inbox permissions belong to /inbox/{id}/message. Do not fall back to
        # a mirrored Room body when an event has been hidden or reclassified.
        message = None
        if not events:
            message = await db.scalar(select(Message).where(
                Message.room == room, Message.task_id == task_id, Message.status == "request",
                Message.to_agent.is_(None), Message.from_agent == task.created_by,
                Message.in_reply_to.is_(None)).order_by(Message.id).limit(1))
        return {"events": events, "links": links, "ci_attempts": checks, "message": None if not message else {
            "source": "Офис", "sender": display(message.from_agent), "at": message.created_at,
            "text": display(message.body), "attachments": []}}
