"""One rule for reading personal cards and incoming items: the owner, Duet and DOT see them, others do not.

The Room tools boundary opens every call with `reading_as`. Queries that list cards, messages or events add
`visible`. Code of the server itself runs without a reader and sees everything."""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, exists, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import personal_keepers
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.room.lease_check import instance_profile, resolve_instance
from vera_shared.room.personal import (
    DOT_ACCOUNTS,
    PRIVATE_PROJECTS,
    is_personal,
    private_project,
    private_recipient,
)
from vera_shared.room.task_errors import PersonalCard, TaskNotFound
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

_INBOX_CARD = re.compile(r"vera-inbox-([1-9][0-9]{0,18})")
_EVENT_ID = re.compile(r"[1-9][0-9]{0,18}")
_reads_personal: ContextVar[bool] = ContextVar("reads_personal", default=True)
# lower() of a database may leave Cyrillic capitals alone, so both spellings are listed.
_NAMES = sorted(PRIVATE_PROJECTS | {name.capitalize() for name in PRIVATE_PROJECTS})


async def reader(principal: str, instance: str | None) -> bool:
    """DOT shares its account with developers, so its name comes from the verified instance."""
    if private_recipient(principal, None):
        return True
    if not instance or principal not in DOT_ACCOUNTS:
        return False
    await personal_keepers.refresh()
    return private_recipient(principal, await verified_session(principal, instance))


async def verified_session(principal: str, instance: str | None) -> str | None:
    """The session name bound to the handle, not the one a caller writes."""
    return (await instance_profile(principal, instance)).get("session") if instance else None


@contextmanager
def reading_as(personal: bool) -> Iterator[None]:
    """Everything read inside the block is read for this caller."""
    token = _reads_personal.set(personal)
    try:
        yield
    finally:
        _reads_personal.reset(token)


def may_name(card: Any) -> bool:
    """The caller of this moment may learn that the card exists."""
    return _reads_personal.get() or not is_personal(card)


def personal_card(card: Any) -> ColumnElement[bool]:
    """`is_personal` as a condition of a query. Never NULL, so the negation works too."""
    unmarked = and_(card.personal.is_(None), func.lower(func.trim(func.coalesce(card.project, ""))).in_(_NAMES))
    return or_(card.personal.is_(True), unmarked)


def visible(room: Any, task_id: Any) -> ColumnElement[bool]:
    """The condition of a list query. A message without a card stays visible."""
    if _reads_personal.get():
        return true()
    card = aliased(Task)
    return ~exists().where(card.room == room, card.task_id == task_id, personal_card(card))


async def _hidden(room: str, task_id: str) -> bool:
    async with get_session() as s:
        row = (await s.execute(select(Task.project, Task.personal).where(
            Task.room == room, Task.task_id == task_id))).first()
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


def _ref_events(refs: list[Any] | None) -> set[str]:
    return {str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}


def _event_ids(task_id: str, refs: list[Any] | None) -> set[str]:
    """The incoming items a card was made from."""
    found = _ref_events(refs)
    if named := _INBOX_CARD.fullmatch(task_id):
        found.add(named[1])
    return {ident for ident in found if _EVENT_ID.fullmatch(ident)}


def _items(events: set[str]) -> ColumnElement[bool]:
    return and_(Item.source_kind == "event", Item.source_ref.in_(events))


async def initial_mark(db: AsyncSession, project: str | None, task_id: str,
                       refs: list[Any] | None) -> bool:
    """A new card takes the mark of its incoming items. Without one it follows the project it was sorted into.

    An item nobody has decided about and no project: the card stays closed. So does a damaged reference."""
    if any(not _EVENT_ID.fullmatch(ref) for ref in _ref_events(refs)):
        return True
    if events := _event_ids(task_id, refs):
        marks = (await db.scalars(select(Item.personal).where(_items(events)))).all()
        if True in marks:
            return True
        if len(marks) == len(events) and None not in marks:
            return False
        if not (project or "").strip():
            return True
    return private_project(project)


async def event_open(event_id: int) -> bool:
    """An incoming item is personal until somebody clears its mark."""
    async with get_session() as s:
        return await s.scalar(select(Item.personal).where(_items({str(event_id)}))) is False


async def personal_card_events(db: AsyncSession, event_ids: set[int]) -> set[int]:
    """Which of these events have a personal Office card made from them."""
    wanted = {str(ident) for ident in event_ids}
    cards = await db.execute(select(Task.task_id, Task.refs, Task.project, Task.personal).where(
        Task.room == office_room(), Task.personal.is_not(False)))
    personal = {card.task_id: _event_ids(card.task_id, card.refs) for card in cards if is_personal(card)}
    items = await db.execute(select(Item.source_ref, Item.task_id).where(_items(wanted)))
    linked = {ref for ref, task_id in items if task_id in personal}
    return {int(ident) for ident in wanted & linked.union(*personal.values())}


async def holds_card_of(event_id: int, principal: str, instance: str | None) -> bool:
    """The caller holds the card the server made from this item now. Anybody may write refs, so only the number of
    the card counts. A personal card or item stays closed."""
    if not instance:
        return False
    async with get_session() as s:
        who = await resolve_instance(s, principal, instance)
        card = await s.get(Task, (office_room(), f"vera-inbox-{event_id}"))
        mark = await s.scalar(select(Item.personal).where(_items({str(event_id)})))
        return (who is not None and card is not None and _shows_event(card, event_id, mark)
                and card.lease_holder == principal
                and (card.holder_instance, card.holder_epoch) == (who.instance_id, who.epoch))


def _shows_event(card: Task, event_id: int, mark: bool | None) -> bool:
    return (card.room == office_room() and card.task_id == f"vera-inbox-{event_id}"
            and card.created_by == "office_dashboard" and mark is not True and not is_personal(card)
            and card.holder_instance is not None and _held(card))


def _held(card: Task) -> bool:
    return card.lease_holder is not None and card.lease_until is not None and card.lease_until > utc_naive_now()


async def holder_reads(db: AsyncSession, card: Task, event_id: int) -> bool:
    """The one who holds the card now can open this incoming item himself, by the same rules as `event_get`.

    A run of the broker has no Office tools: its whole task is the text of the card."""
    if not _held(card) or card.lease_holder.startswith(BROKER_PREFIX):
        return False
    if private_recipient(card.lease_holder, None):
        return True
    seat = await db.get(RoomLeaseInstanceRow, card.holder_instance) if card.holder_instance else None
    if seat is not None and seat.principal == card.lease_holder and seat.epoch == card.holder_epoch and private_recipient(
            card.lease_holder, (seat.client_info or {}).get("session")):
        return True
    mark = await db.scalar(select(Item.personal).where(_items({str(event_id)})))
    return mark is False or _shows_event(card, event_id, mark)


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


async def _cards_of(db: AsyncSession, item: Item) -> list[Task]:
    """Every card made from the item: the Office cards named after it and any card with it in refs."""
    ident, office = item.source_ref, office_room()
    named = {(office, f"vera-inbox-{ident}"), (office, item.task_id)}
    # The text search only narrows the scan. The exact reference is compared below, then the cards are locked.
    rows = await db.execute(select(Task.room, Task.task_id, Task.refs).where(or_(
        and_(Task.room == office, Task.task_id.in_([key for _, key in named if key])),
        cast(Task.refs, String).contains(ident))))
    found = [(room, key) for room, key, refs in rows if (room, key) in named or ident in _ref_events(refs)]
    cards = [await db.get(Task, key, with_for_update=True) for key in sorted(found)]
    return [card for card in cards if card is not None]


async def mark_event(*, event_id: int, personal: bool, agent: str, source_kind: str | None = None) -> bool:
    """The same for an incoming item. False means that there is no such item."""
    async with get_session() as s:
        item = await s.scalar(select(Item).where(_items({str(event_id)})).with_for_update())
        if item is None:
            return False
        item.personal = personal
        if personal:
            for card in await _cards_of(s, item):
                await _mark(s, card, True, agent, source_kind)
        return True
