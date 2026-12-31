"""Transactional outbox MCP Events: строка доставки пишется в транзакции события задачи."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import Select, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_events import RoomEventOutboxRow, RoomEventSubscriptionRow
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.timeutil import utc_naive_now

MESSAGE_EVENT = "message"
# Клиент со старым списком событий не видит message, поэтому сообщения можно попросить и через blocker.
MESSAGE_CARRIER = "blocker"
DOT = "dot"
EVENT_NAMESPACE = uuid.UUID("6f1c3a52-0b7e-5d4f-9a31-7e2b8c4d1f90")

# kind журнала задачи -> имя события MCP Events
EVENT_NAME_BY_KIND: dict[str, str] = {
    "created": "ready", "released": "ready", "unblocked": "ready",
    "lease_expired": "ready", "resumed": "ready",
    "done": "result", "review": "result",
    "blocked": "blocker", "question": "blocker", "waiting": "blocker",
}


def event_id_for(room: str, task_id: str, revision: int, kind: str) -> str:
    return str(uuid.uuid5(EVENT_NAMESPACE, f"{room}/{task_id}/{revision}/{kind}"))


def build_body(*, event_id: str, name: str, room: str, task_id: str, kind: str, actor: str,
               revision: int, causation_id: str | None = None) -> str:
    stamp = utc_naive_now().isoformat(timespec="seconds") + "Z"
    data = {"task_id": task_id, "room": room, "revision": revision, "kind": kind,
            "correlation_id": f"{room}/{task_id}", "causation_id": causation_id, "actor": actor}
    return json.dumps({"eventId": event_id, "name": name, "timestamp": stamp, "data": data,
                       "cursor": None}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _matches(sub: RoomEventSubscriptionRow, task_id: str | None, kind: str) -> bool:
    return (sub.task_id is None or sub.task_id == task_id) and (not sub.kinds or kind in sub.kinds)


def _active(room: str, *names: str) -> Select[tuple[RoomEventSubscriptionRow]]:
    return select(RoomEventSubscriptionRow).where(
        RoomEventSubscriptionRow.room == room, RoomEventSubscriptionRow.event_name.in_(names),
        RoomEventSubscriptionRow.status == "active",
        RoomEventSubscriptionRow.expires_at > utc_naive_now())


async def _card_is_personal(db: AsyncSession, room: str, task_id: str) -> bool:
    card = await db.get(RoomTaskRow, (room, task_id))
    return card is not None and is_personal(card)


def _opens_personal(principal: str, *, message: bool) -> bool:
    return private_recipient(principal, None) or (message and principal == DOT)


async def may_notify(db: AsyncSession, principal: str, room: str, task_id: str, *,
                     message: bool = False) -> bool:
    """О личной карточке узнаёт Дуэт, а DOT только из сообщения, которое адресовано ему (решение владельца)."""
    if _opens_personal(principal, message=message):
        return True
    return not await _card_is_personal(db, room, task_id)


async def _queued_for(db: AsyncSession, sub_ids: list[str], event_id: str) -> set[str]:
    """Подписки, которым это событие уже поставлено: один запрос на всех."""
    q = select(RoomEventOutboxRow.subscription_id).where(
        RoomEventOutboxRow.subscription_id.in_(sub_ids), RoomEventOutboxRow.event_id == event_id)
    return set((await db.execute(q)).scalars())


async def _previous_by_sub(db: AsyncSession, sub_ids: list[str],
                           task_id: str) -> dict[str, RoomEventOutboxRow]:
    """Последняя строка каждой подписки по задаче: один запрос на всех."""
    if not sub_ids:
        return {}
    last = (select(func.max(RoomEventOutboxRow.id))
            .where(RoomEventOutboxRow.subscription_id.in_(sub_ids),
                   RoomEventOutboxRow.task_id == task_id)
            .group_by(RoomEventOutboxRow.subscription_id))
    q = select(RoomEventOutboxRow).where(RoomEventOutboxRow.id.in_(last))
    return {r.subscription_id: r for r in (await db.execute(q)).scalars()}


async def enqueue_task_event(db: AsyncSession, row: RoomTaskEventRow) -> list[RoomEventOutboxRow]:
    """Вызывается из record_event: откат транзакции откатывает и outbox.

    Самопетля: актор-подписчик реагирует на своё пробуждение (причина — событие, ранее
    поставленное этой же подписке) и снова порождает событие того же имени — такое
    событие не ставится. Результат или блокер от того же актора доставляются.
    """
    name = EVENT_NAME_BY_KIND.get(row.kind)
    if name is None:
        return []
    revision, now, actor = row.id, utc_naive_now(), row.agent or "system"
    event_id = event_id_for(row.room, row.task_id, revision, row.kind)
    queued: list[RoomEventOutboxRow] = []
    subs = [sub for sub in (await db.execute(_active(row.room, name))).scalars()
            if _matches(sub, row.task_id, row.kind)]
    if not subs:
        return queued
    seen = await _queued_for(db, [sub.id for sub in subs], event_id)
    subs = [sub for sub in subs if sub.id not in seen]
    closed = [sub for sub in subs if not _opens_personal(sub.principal, message=False)]
    if closed and await _card_is_personal(db, row.room, row.task_id):
        subs = [sub for sub in subs if sub not in closed]
    previous = await _previous_by_sub(db, [sub.id for sub in subs if sub.principal == actor],
                                      row.task_id)
    for sub in subs:
        prev = previous.get(sub.id)
        if prev is not None and prev.event_name == name:
            continue
        out = RoomEventOutboxRow(
            subscription_id=sub.id, event_id=event_id, event_name=name, task_id=row.task_id,
            body=build_body(event_id=event_id, name=name, room=row.room, task_id=row.task_id,
                            kind=row.kind, actor=actor, revision=revision,
                            causation_id=prev.event_id if prev else None),
            source_event_id=row.id, next_attempt_at=now)
        db.add(out)
        queued.append(out)
    await db.flush()
    return queued


def _message_kind(sub: RoomEventSubscriptionRow, status: str) -> str | None:
    """Через blocker сообщения идут только тем, кто назвал их в kind."""
    if sub.event_name == MESSAGE_EVENT:
        return status
    return MESSAGE_EVENT if MESSAGE_EVENT in sub.kinds else None


async def accepts_account_notice(db: AsyncSession, room: str, principal: str, status: str) -> bool:
    """Whether an active subscriber can receive a neutral room message without a task."""
    query = _active(room, MESSAGE_EVENT, MESSAGE_CARRIER).where(
        RoomEventSubscriptionRow.principal == principal, RoomEventSubscriptionRow.task_id.is_(None))
    return any((kind := _message_kind(sub, status)) is not None and _matches(sub, "", kind)
               for sub in await db.scalars(query))


async def enqueue_message_event(db: AsyncSession, row: RoomMessageRow) -> None:
    """Адресату сообщения: номер, статус и автор без текста. Пишется в транзакции самого сообщения."""
    if row.to_agent is None or row.to_agent == row.from_agent:
        return
    task_id = row.task_id or ""
    event_id = event_id_for(row.room, task_id, row.id, MESSAGE_EVENT)
    subs = _active(row.room, MESSAGE_EVENT, MESSAGE_CARRIER).where(RoomEventSubscriptionRow.principal == row.to_agent)
    for sub in (await db.execute(subs)).scalars():
        kind = _message_kind(sub, row.status)
        if (kind is not None and _matches(sub, row.task_id, kind)
                and await may_notify(db, sub.principal, row.room, task_id, message=True)):
            db.add(RoomEventOutboxRow(
                subscription_id=sub.id, event_id=event_id, event_name=sub.event_name, task_id=task_id,
                body=build_body(event_id=event_id, name=sub.event_name, room=row.room, task_id=task_id,
                                kind=kind, actor=row.from_agent, revision=row.id),
                source_event_id=row.id, next_attempt_at=utc_naive_now()))
    await db.flush()


def announces_message(row: RoomEventOutboxRow, room: str) -> bool:
    return row.source_event_id is not None and row.event_id == event_id_for(
        room, row.task_id, row.source_event_id, MESSAGE_EVENT)


def parse_body(body: str) -> dict[str, Any]:
    return json.loads(body)


TERMINAL_STATUSES = ("delivered", "dropped", "failed", "revoked")


async def prune_outbox(db: AsyncSession, *, older_than_days: int = 30) -> int:
    """Удаляет завершённые строки старше N суток; pending не трогает. Пока не подключено к циклу."""
    cutoff = utc_naive_now() - timedelta(days=older_than_days)
    res = await db.execute(delete(RoomEventOutboxRow).where(
        RoomEventOutboxRow.status.in_(TERMINAL_STATUSES), RoomEventOutboxRow.created_at < cutoff))
    return int(res.rowcount or 0)
