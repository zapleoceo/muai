"""One rule for reading personal cards and incoming items: the owner, Duet and DOT see them, others do not.

The Room tools boundary opens every call with `reading_as`. Queries that list cards, messages or events add
`visible`. Code of the server itself runs without a reader and sees everything."""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.lease_instances import instance_profile
from vera_shared.room.personal import (
    PRIVATE_PROJECTS,
    is_personal,
    private_project,
    private_recipient,
)
from vera_shared.room.task_errors import PersonalCard, TaskNotFound
from vera_shared.room.task_events import record_event

_INBOX_CARD = re.compile(r"vera-inbox-([1-9][0-9]{0,18})")
_EVENT_ID = re.compile(r"[1-9][0-9]{0,18}")
_reads_personal: ContextVar[bool] = ContextVar("reads_personal", default=True)
# lower() of a database may leave Cyrillic capitals alone, so both spellings are listed.
_NAMES = sorted(PRIVATE_PROJECTS | {name.capitalize() for name in PRIVATE_PROJECTS})


async def reader(principal: str, instance: str | None) -> bool:
    """DOT shares its account with developers, so its name comes from the verified instance."""
    if private_recipient(principal, None):
        return True
    if not instance or not private_recipient(principal, "DOT"):
        return False
    return private_recipient(principal, (await instance_profile(principal, instance)).get("session"))


@contextmanager
def reading_as(personal: bool) -> Iterator[None]:
    """Everything read inside the block is read for this caller."""
    token = _reads_personal.set(personal)
    try:
        yield
    finally:
        _reads_personal.reset(token)


def visible(room: Any, task_id: Any) -> ColumnElement[bool]:
    """The condition of a list query. A message without a card stays visible."""
    if _reads_personal.get():
        return true()
    card = aliased(Task)
    unmarked = and_(card.personal.is_(None), func.lower(func.trim(card.project)).in_(_NAMES))
    return ~exists().where(card.room == room, card.task_id == task_id,
                           or_(card.personal.is_(True), unmarked))


async def _hidden(room: str, task_id: str) -> bool:
    async with get_session() as s:
        row = await s.get(Task, (room, task_id))
        return row is not None and is_personal(row)


async def require_readable(room: str, task_id: str) -> None:
    """The check of a tool that names its card."""
    if not _reads_personal.get() and await _hidden(room, task_id):
        raise PersonalCard(task_id)


async def push_view(message: dict[str, Any]) -> dict[str, Any]:
    """A webhook reaches an account, not a verified session. Only Duet gets the text of a personal card."""
    if (not message.get("task_id") or private_recipient(message.get("to") or "", None)
            or not await _hidden(message["room"], message["task_id"])):
        return message
    return {**message, "body": ""}


def _event_ids(task_id: str, refs: list[Any] | None) -> set[str]:
    """The incoming items a card was made from."""
    found = {str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}
    if named := _INBOX_CARD.fullmatch(task_id):
        found.add(named[1])
    return {ident for ident in found if _EVENT_ID.fullmatch(ident)}


def _items(events: set[str]) -> ColumnElement[bool]:
    return and_(Item.source_kind == "event", Item.source_ref.in_(events))


async def initial_mark(db: AsyncSession, project: str | None, task_id: str,
                       refs: list[Any] | None) -> bool:
    """A new card takes the mark of its incoming items. Without one it follows the project."""
    if events := _event_ids(task_id, refs):
        marks = (await db.scalars(select(Item.personal).where(_items(events)))).all()
        if True in marks:
            return True
        if len(marks) == len(events) and None not in marks:
            return False
    return private_project(project)


async def event_open(event_id: int) -> bool:
    """An incoming item is personal until somebody clears its mark."""
    async with get_session() as s:
        return await s.scalar(select(Item.personal).where(_items({str(event_id)}))) is False


async def _mark(db: AsyncSession, card: Task, personal: bool, agent: str, source_kind: str | None) -> None:
    changed, card.personal = is_personal(card) != personal, personal
    if changed:
        await record_event(db, room=card.room, task_id=card.task_id, kind="metadata_updated", agent=agent,
                           source_kind=source_kind, data={"personal": personal},
                           text="Отмечена как личная" if personal else "Отметка «личное» снята")


async def mark_card(*, room: str, task_id: str, personal: bool, agent: str,
                    source_kind: str | None = None) -> None:
    """Set or clear the mark. A personal card also closes the items it came from, clearing opens the card alone."""
    async with get_session() as s:
        card = await s.get(Task, (room, task_id), with_for_update=True)
        if card is None:
            raise TaskNotFound(room, task_id)
        await _mark(s, card, personal, agent, source_kind)
        if personal and (events := _event_ids(task_id, card.refs)):
            await s.execute(update(Item).where(_items(events)).values(personal=True))


async def mark_event(*, event_id: int, personal: bool, agent: str, source_kind: str | None = None) -> bool:
    """The same for an incoming item. False means that there is no such item."""
    async with get_session() as s:
        item = await s.scalar(select(Item).where(_items({str(event_id)})).with_for_update())
        if item is None:
            return False
        item.personal = personal
        if personal:
            names = {f"vera-inbox-{event_id}", item.task_id or ""}
            for card in await s.scalars(select(Task).where(Task.task_id.in_(names)).with_for_update()):
                await _mark(s, card, True, agent, source_kind)
        return True
