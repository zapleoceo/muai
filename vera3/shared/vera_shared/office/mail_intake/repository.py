"""SQL приёма входящих: курсор, письма после курсора, журнал сигналов, карточки и запись."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.messages import add_message
from vera_shared.room.privacy import initial_mark
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES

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


@dataclass(frozen=True)
class Mail:
    id: int
    account: str
    sender: str | None
    subject: str | None


_sender = EventRow.metadata_["from"].as_string()
_subject = EventRow.metadata_["subject"].as_string()


async def events_after(s: AsyncSession, after_id: int, limit: int,
                       accounts: frozenset[str]) -> list[Mail]:
    """Только поля предварительного отбора. Не загружаем всю строку или весь JSON."""
    if not accounts:
        return []
    headers = select(EventRow.id, EventRow.account, _sender, _subject).where(
        EventRow.source == SOURCE, EventRow.id > after_id,
        func.lower(EventRow.account).in_(sorted(accounts)),
    ).order_by(EventRow.id).limit(limit)
    return [Mail(*row) for row in await s.execute(headers)]


async def mail_text(s: AsyncSession, mail: Mail) -> str | None:
    """Между отбором и чтением строка могла измениться."""
    return await s.scalar(select(EventRow.content_text).where(
        EventRow.source == SOURCE, EventRow.id == mail.id, EventRow.account == mail.account,
        _sender == mail.sender, _subject == mail.subject,
    ))


async def seen(s: AsyncSession, key: str) -> OfficeMailItemRow | None:
    """Вернуть ранее принятое решение вместе со ссылками, если сигнал уже проверен."""
    return await s.get(OfficeMailItemRow, key)


async def bind_attempt(s: AsyncSession, event_id: int, key: str, tasks: list[str], now: datetime) -> None:
    """Фиксируем проверенную попытку и для копии письма. В общий журнал не попадают реквизиты письма."""
    body = {"decision": "action" if tasks else "memory", "id": str(event_id), "ci_key": key,
            "task_ids": tasks, "task_id": tasks[0] if tasks else None, "at": now.isoformat() + "Z",
            "reason": ("CI · попытка проверена, исполнитель указан в карточке" if tasks else
                       "CI · нет подтверждённого сбоя, требующего отдельного поручения")}
    insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
    stmt = insert(Item).values(kind="inbox_receipt", id=str(event_id), body=body)
    await s.execute(stmt.on_conflict_do_update(
        index_elements=[Item.kind, Item.id], set_={"body": stmt.excluded.body},
        where=Item.body["task_id"].as_string().is_(None)))


async def add_item(s: AsyncSession, *, key: str, kind: str,
                   decision: str, reason: str | None, task_ids: list[str],
                   now: datetime, event_id: int | None = None, source_key: str | None = None,
                   data: dict[str, Any] | None = None) -> None:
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


async def failures(s: AsyncSession, task_id: str) -> list[RoomTaskEventRow]:
    """События падений на карточке по порядку."""
    return list((await s.execute(select(RoomTaskEventRow).where(
        RoomTaskEventRow.room == ROOM, RoomTaskEventRow.task_id == task_id,
        RoomTaskEventRow.kind == "ci_failed", RoomTaskEventRow.agent == AGENT,
    ).order_by(RoomTaskEventRow.id))).scalars())


async def close_card(s: AsyncSession, row: RoomTaskRow, *, fencing: int, data: dict[str, Any],
                     to_agent: str | None) -> None:
    """Запись о закрытии с доказательством и весть бывшему держателю."""
    await record_event(s, room=row.room, task_id=row.task_id, kind="done", agent=AGENT,
                       fencing_token=fencing, text=row.note,
                       data={"status": "done", "incident": data}, source_kind=SERVICE)
    if to_agent:
        await add_message(s, room=row.room,
                          message_id=_message_id("closed", row.task_id, to_agent),
                          from_agent=AGENT, to_agent=to_agent, task_id=row.task_id,
                          body=row.note, status="info")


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
                    refs: list[dict[str, str]], next_action: str,
                    now: datetime) -> RoomTaskRow | None:
    """None — задача IT STEP: ведётся только в Jira, карточка не заводится."""
    if is_jira_only(project, task_id):
        return None
    row = RoomTaskRow(room=ROOM, task_id=task_id, title=title, created_by=AGENT,
                      status="open", fencing_token=0, paths=[], project=project,
                      refs=refs, next_action=next_action, created_at=now, updated_at=now,
                      personal=await initial_mark(s, project, task_id, refs))
    s.add(row)
    await record_event(s, room=ROOM, task_id=task_id, kind="created", agent=AGENT, text=title,
                       source_kind=SERVICE)
    return row
