"""SQL приёма входящих: курсор, письма после курсора, журнал сигналов, карточки и запись."""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.mail_intake.ci_rules import LIVE_STATUSES
from vera_shared.room.messages import add_message
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

AGENT = "intake"
ROOM = "main"
SOURCE = "gmail"


async def cursor(s: AsyncSession, consumer: str) -> int | None:
    row = await s.get(OfficeMailCursorRow, consumer)
    return None if row is None else row.last_event_id


async def lock_cursor(s: AsyncSession, consumer: str) -> int | None:
    """Блокировка строки курсора: два прохода над одним письмом идут по очереди."""
    row = await s.get(OfficeMailCursorRow, consumer, with_for_update=True,
                      populate_existing=True)
    return None if row is None else row.last_event_id


async def set_cursor(s: AsyncSession, consumer: str, event_id: int, now: datetime) -> None:
    row = await s.get(OfficeMailCursorRow, consumer, with_for_update=True)
    if row is None:
        s.add(OfficeMailCursorRow(consumer=consumer, last_event_id=event_id, updated_at=now))
    elif event_id > row.last_event_id:
        row.last_event_id, row.updated_at = event_id, now


async def newest_event_id(s: AsyncSession) -> int:
    return (await s.scalar(select(func.max(EventRow.id)).where(EventRow.source == SOURCE))) or 0


async def events_after(s: AsyncSession, after_id: int, limit: int,
                       accounts: frozenset[str]) -> list[EventRow]:
    """Только письма доверенных ящиков: чужие строки и их тела даже не читаются."""
    if not accounts:
        return []
    return list((await s.execute(select(EventRow).where(
        EventRow.source == SOURCE, EventRow.id > after_id,
        func.lower(EventRow.account).in_(sorted(accounts)),
    ).order_by(EventRow.id).limit(limit))).scalars())


async def seen(s: AsyncSession, key: str) -> bool:
    return await s.get(OfficeMailItemRow, key) is not None


async def add_item(s: AsyncSession, *, key: str, kind: str, event_id: int, source_key: str,
                   decision: str, reason: str | None, task_ids: list[str],
                   data: dict[str, Any] | None, now: datetime) -> None:
    s.add(OfficeMailItemRow(key=key, kind=kind, event_id=event_id, source_key=source_key,
                              decision=decision, reason=reason, task_ids=task_ids, data=data,
                              created_at=now))
    await s.flush()


async def live_cards(s: AsyncSession) -> list[RoomTaskRow]:
    """Живые карточки комнаты без блокировки; ссылки сверяет вызывающий."""
    return list((await s.execute(select(RoomTaskRow).where(
        RoomTaskRow.room == ROOM, RoomTaskRow.status.in_(LIVE_STATUSES),
    ).order_by(RoomTaskRow.task_id))).scalars())


async def lock_card(s: AsyncSession, task_id: str) -> RoomTaskRow | None:
    """Под блокировкой строки: держатель и аренда читаются заново, а не из списка."""
    row = await s.get(RoomTaskRow, (ROOM, task_id), with_for_update=True,
                      populate_existing=True)
    return row if row is not None and row.status in LIVE_STATUSES else None


def _message_id(key: str, task_id: str, to_agent: str) -> str:
    digest = hashlib.sha256(f"{key}|{task_id}|{to_agent}".encode()).hexdigest()[:32]
    return f"intake-{digest}"


async def mark_failure(s: AsyncSession, row: RoomTaskRow, *, key: str, text: str,
                       data: dict[str, Any], to_agent: str | None) -> None:
    """Событие на карточке и, если есть кому, сообщение-побудка — в одной транзакции."""
    await record_event(s, room=row.room, task_id=row.task_id, kind="ci_failed", agent=AGENT,
                       fencing_token=row.fencing_token, text=text, data=data,
                       source_kind=SERVICE)
    if to_agent:
        await add_message(s, room=row.room, message_id=_message_id(key, row.task_id, to_agent),
                          from_agent=AGENT, to_agent=to_agent, task_id=row.task_id,
                          body=text, status="request")


async def open_card(s: AsyncSession, *, task_id: str, title: str, project: str,
                    refs: list[dict[str, str]], next_action: str, now: datetime) -> RoomTaskRow:
    row = RoomTaskRow(room=ROOM, task_id=task_id, title=title, created_by=AGENT,
                      status="open", fencing_token=0, paths=[], project=project,
                      refs=refs, next_action=next_action, created_at=now, updated_at=now)
    s.add(row)
    await record_event(s, room=ROOM, task_id=task_id, kind="created", agent=AGENT, text=title,
                       source_kind=SERVICE)
    return row
