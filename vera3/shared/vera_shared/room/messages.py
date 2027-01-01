"""Room messages, idempotent posting, and cursor reads.

BIGSERIAL can commit id 2 before id 1, causing a cursor to skip id 1 forever.
Writers never wait for each other: reads and `ack` stop before an id that may still appear
(`commit_order`).
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomCursorRow, RoomMessageRow, RoomTaskRow
from vera_shared.room import block_review_reply, commit_order
from vera_shared.room.event_outbox import enqueue_message_event
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.personal import addressee
from vera_shared.room.privacy import visible
from vera_shared.room.session_labels import _exclusive_labels
from vera_shared.room.work_request import directed_work
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for
from vera_shared.voice_help.policy import voice_dispatch_id

MESSAGE_STATUSES = ("info", "request", "ack", "question", "in_progress", "done", "blocked")
DEFAULT_CONSUMER = "default"
NOTIFY_CHANNEL = "room_messages"
TABLE = RoomMessageRow.__tablename__


class MessageConflict(ValueError):
    """message_id уже занят другим автором или другим содержимым."""


class RequestTaskRequired(ValueError):
    """A request cannot be published without a task card in the same room."""

    def __init__(self) -> None:
        super().__init__("task_required: заведи карточку через room_task_open или room_task_intake и передай task_id этой комнаты")


def message_dict(r: RoomMessageRow) -> dict[str, Any]:
    return {"id": r.id, "room": r.room, "message_id": r.message_id, "from": r.from_agent,
            "session": r.from_session, "to": r.to_agent, "task_id": r.task_id,
            "in_reply_to": r.in_reply_to, "status": r.status, "body": r.body,
            "at": r.created_at.isoformat()}


async def _last(s: AsyncSession, room: str) -> int:
    return await s.scalar(select(func.max(RoomMessageRow.id)).where(RoomMessageRow.room == room)) or 0


async def _settled(s: AsyncSession, room: str) -> int:
    """Последний id, до которого лента полна. Читать строки только после этого вызова."""
    return await commit_order.settled(s, TABLE, await _last(s, room))


async def held_back(room: str, message_id: int | None = None) -> bool:
    """Сообщение (без номера — последнее в комнате) ждёт конца чужой транзакции."""
    async with get_session() as s:
        last = await _last(s, room)
        return await commit_order.settled(s, TABLE, last) < (last if message_id is None else message_id)


async def _notify(s: AsyncSession, row: RoomMessageRow) -> None:
    """Postgres доставит NOTIFY только при commit: откат записи сигнала не даёт."""
    if s.bind.dialect.name == "postgresql":
        signal = json.dumps({"room": row.room, "to": row.to_agent})
        if (row.status == "ack" and (row.task_id or "").startswith("help-vc-")
                and row.in_reply_to in (voice_dispatch_id(row.task_id),
                                        voice_dispatch_id(row.task_id, fallback=True))):
            await s.execute(text("SELECT pg_notify('voice_dispatch_ack', :room)"), {"room": row.room})
        await s.execute(text("SELECT pg_notify(:ch, :signal)"), {"ch": NOTIFY_CHANNEL, "signal": signal})


async def add_message(s: AsyncSession, *, room: str, message_id: str, from_agent: str,
                      body: str, to_agent: str | None = None, task_id: str | None = None,
                      in_reply_to: str | None = None, status: str = "info") -> RoomMessageRow:
    """Запись в транзакции вызывающего: сообщение фиксируется вместе с его правкой."""
    if status not in MESSAGE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(MESSAGE_STATUSES)}")
    await commit_order.announce(s, TABLE)
    row = RoomMessageRow(room=room, message_id=message_id, from_agent=from_agent, body=body,
                         to_agent=to_agent, task_id=task_id, in_reply_to=in_reply_to,
                         status=status)
    s.add(row)
    await s.flush()
    await enqueue_message_event(s, row)
    await _notify(s, row)
    return row


async def _existing(room: str, message_id: str) -> RoomMessageRow | None:
    async with get_session() as s:
        return (await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.room == room, RoomMessageRow.message_id == message_id,
        ))).scalar_one_or_none()


async def already_posted(room: str, message_id: str) -> bool:
    """Allow an idempotent retry to retain the original snapshot validation result."""
    return await _existing(room, message_id) is not None


async def find_message(room: str, message_id: str) -> dict[str, Any] | None:
    row = await _existing(room, message_id)
    return message_dict(row) if row is not None else None


def _same_payload(r: RoomMessageRow, payload: dict[str, Any]) -> bool:
    return all(getattr(r, k) == v for k, v in payload.items())


async def post_message(*, room: str, message_id: str, from_agent: str, body: str,
                       to_agent: str | None = None, task_id: str | None = None,
                       in_reply_to: str | None = None, status: str = "info",
                       from_session: str | None = None, instance: str | None = None,
                       validate_row: Callable[[RoomMessageRow], None] | None = None,
                       settle: Callable[[AsyncSession], Awaitable[None]] | None = None,
                       ) -> tuple[dict[str, Any], bool]:
    """(сообщение, deduped). Повтор того же message_id с тем же содержимым — дубль, не ошибка.

    settle: запись вместе с сообщением, одна транзакция. Её ошибка отменяет и сообщение, повтор её не запускает."""
    if status not in MESSAGE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(MESSAGE_STATUSES)}")
    to_agent = addressee(to_agent)
    requires_task = status == "request" or directed_work(body, to_agent)
    if requires_task and not (task_id or "").strip():
        raise RequestTaskRequired
    payload = {"from_agent": from_agent, "body": body, "to_agent": to_agent,
               "task_id": task_id, "in_reply_to": in_reply_to, "status": status}
    try:
        async with get_session() as s:
            review_reply = (status in ("blocked", "done", "info") and task_id and instance and in_reply_to
                            and in_reply_to.startswith(block_review_reply.REQUEST_PREFIX))
            identity = await resolve_instance(s, from_agent, instance) if review_reply else None
            task = None
            if task_id is not None:
                task = await s.get(RoomTaskRow, (room, task_id), with_for_update=True)
                if requires_task and task is None:
                    raise RequestTaskRequired
                if await attestation_for(s, room, task_id):
                    raise MessageConflict("attested task cannot post through generic room_post")
            if settle is not None and not await s.scalar(select(RoomMessageRow.id).where(
                    RoomMessageRow.room == room, RoomMessageRow.message_id == message_id)):
                await settle(s)
            await commit_order.announce(s, TABLE)
            row = RoomMessageRow(room=room, message_id=message_id,
                                 from_session=from_session, **payload)
            s.add(row)
            await s.flush()
            await s.refresh(row)
            if validate_row is not None:
                validate_row(row)
            if identity and task:
                await block_review_reply.record_reply(s, task, row, identity)
            await enqueue_message_event(s, row)
            await _notify(s, row)
            return message_dict(row), False
    except IntegrityError:
        prior = await _existing(room, message_id)
        if prior is None:
            raise
        if not _same_payload(prior, payload):
            raise MessageConflict(
                f"message_id {message_id!r} already used by {prior.from_agent} "
                "with a different payload") from None
        return message_dict(prior), True


async def _cursor(agent: str, room: str, consumer: str) -> int:
    async with get_session() as s:
        row = await s.get(RoomCursorRow, (agent, room, consumer))
        return row.last_message_id if row else 0


async def ack(*, agent: str, room: str, consumer: str, up_to_id: int) -> int:
    """Подтвердить обработку до up_to_id включительно. Курсор только растёт и не
    уходит дальше последнего сообщения, до которого лента комнаты полна."""
    async with get_session() as s:
        last = await _settled(s, room)
        row = await s.get(RoomCursorRow, (agent, room, consumer), with_for_update=True)
        if row is None:
            row = RoomCursorRow(agent=agent, room=room, consumer=consumer, last_message_id=0)
            s.add(row)
        row.last_message_id = max(row.last_message_id or 0, min(up_to_id, last))
        row.updated_at = utc_naive_now()
        return row.last_message_id


def _for_me(*, agent: str, room: str, labels: Iterable[str], session: str | None,
            to: str | None, exclude_system: bool) -> list[Any]:
    """Чужие сообщения мне или всем: одно правило для чтения и для ожидания."""
    recipients = [RoomMessageRow.to_agent.is_(None), RoomMessageRow.to_agent == agent]
    if labels:
        recipients.append(RoomMessageRow.to_agent.in_(labels))
    rules = [
        RoomMessageRow.room == room,
        RoomMessageRow.from_agent != agent if session is None else or_(
            RoomMessageRow.from_agent != agent,
            and_(RoomMessageRow.from_session.is_not(None),
                 RoomMessageRow.from_session != session)),
        or_(*recipients), visible(RoomMessageRow.room, RoomMessageRow.task_id),
    ]
    if to is not None:
        rules.append(RoomMessageRow.to_agent == to)
    if exclude_system:
        rules.append(~RoomMessageRow.body.startswith("OFFICE_RUNTIME_V1\n", autoescape=True))
    return rules


async def own_labels(*, agent: str, room: str, reserved: Iterable[str] = ()) -> set[str]:
    async with get_session() as s:
        return await _exclusive_labels(s, room, agent, reserved)


async def first_unread(*, agent: str, room: str, consumer: str, labels: Iterable[str],
                       after_id: int | None = None, to: str | None = None,
                       exclude_system: bool = False, session: str | None = None) -> int | None:
    """Номер первого непрочитанного одним запросом. Можно ли его уже отдать, говорит `held_back`."""
    after = after_id if after_id is not None else func.coalesce(
        select(RoomCursorRow.last_message_id).where(
            RoomCursorRow.agent == agent, RoomCursorRow.room == room,
            RoomCursorRow.consumer == consumer).scalar_subquery(), 0)
    async with get_session() as s:
        return await s.scalar(select(RoomMessageRow.id).where(RoomMessageRow.id > after, *_for_me(
            agent=agent, room=room, labels=labels, session=session, to=to,
            exclude_system=exclude_system)).order_by(RoomMessageRow.id).limit(1))


async def inbox(*, agent: str, room: str, consumer: str, limit: int,
                since_id: int | None = None, to: str | None = None,
                kind: str | None = None, exclude_system: bool = False,
                task_id: str | None = None, session: str | None = None,
                after_id: int | None = None,
                reserved: Iterable[str] = ()) -> tuple[list[dict[str, Any]], int]:
    """Чужие сообщения мне или всем после курсора (или since_id) и сам курсор. Курсор
    не двигает: подтверждение — отдельный `ack` после обработки."""
    cursor = await _cursor(agent, room, consumer)
    if since_id is not None and after_id is not None:
        raise ValueError("since_id and after_id are mutually exclusive")
    after = cursor if since_id is None and after_id is None else (
        after_id if after_id is not None else since_id)
    async with get_session() as s:
        labels = await _exclusive_labels(s, room, agent, reserved)
        q = select(RoomMessageRow).where(
            RoomMessageRow.id > after, RoomMessageRow.id <= await _settled(s, room),
            *_for_me(agent=agent, room=room, labels=labels, session=session, to=to,
                     exclude_system=exclude_system))
        if kind is not None:
            q = q.where(RoomMessageRow.status == kind)
        if task_id is not None:
            q = q.where(RoomMessageRow.task_id == task_id)
        rows = (await s.execute(q.order_by(RoomMessageRow.id).limit(limit))).scalars().all()
    return [message_dict(r) for r in rows], cursor


async def history(*, room: str, limit: int, before_id: int | None = None,
                  task_id: str | None = None, after_id: int | None = None,
                  to: str | None = None, kind: str | None = None,
                  exclude_system: bool = False,
                  ) -> list[dict[str, Any]]:
    q = select(RoomMessageRow).where(
        RoomMessageRow.room == room, visible(RoomMessageRow.room, RoomMessageRow.task_id))
    if before_id is not None:
        q = q.where(RoomMessageRow.id < before_id)
    if after_id is not None:
        q = q.where(RoomMessageRow.id > after_id)
    if task_id is not None:
        q = q.where(RoomMessageRow.task_id == task_id)
    if to is not None:
        q = q.where(RoomMessageRow.to_agent == to)
    if kind is not None:
        q = q.where(RoomMessageRow.status == kind)
    if exclude_system:
        q = q.where(~RoomMessageRow.body.startswith("OFFICE_RUNTIME_V1\n",
                                                   autoescape=True))
    async with get_session() as s:
        q = q.where(RoomMessageRow.id <= await _settled(s, room))
        rows = (await s.execute(q.order_by(RoomMessageRow.id.desc()).limit(limit))
                ).scalars().all()
    return [message_dict(r) for r in reversed(rows)]


async def get_message(*, room: str, id: int, task_id: str | None = None,
                      ) -> dict[str, Any] | None:
    """Read one full message, optionally bound to a task, without moving a cursor."""
    async with get_session() as s:
        row = await s.scalar(select(RoomMessageRow).where(
            RoomMessageRow.id == id, RoomMessageRow.room == room,
            visible(RoomMessageRow.room, RoomMessageRow.task_id)))
        if row is None or (task_id is not None and row.task_id != task_id):
            return None
        return message_dict(row)


async def latest_reply(*, room: str, asked: dict[str, str], status: str,
                       after_id: int = 0) -> tuple[int, str] | None:
    """Номер и автор последнего ответа. `asked`: номер обращения → агент, которого спросили."""
    async with get_session() as s:
        found = (await s.execute(select(RoomMessageRow.id, RoomMessageRow.from_agent).where(
            RoomMessageRow.room == room, RoomMessageRow.id > after_id, RoomMessageRow.status == status,
            RoomMessageRow.id <= await _settled(s, room),
            or_(*(and_(RoomMessageRow.in_reply_to == request, RoomMessageRow.from_agent == agent)
                  for request, agent in asked.items())),
        ).order_by(RoomMessageRow.id.desc()).limit(1))).first()
    return (found[0], found[1]) if found else None


async def has_reply(*, room: str, in_reply_to: str, from_agent: str, status: str) -> bool:
    """Есть ли ответ `from_agent` со статусом `status` именно на сообщение `in_reply_to`."""
    async with get_session() as s:
        found = (await s.execute(select(RoomMessageRow.id).where(
            RoomMessageRow.room == room, RoomMessageRow.in_reply_to == in_reply_to,
            RoomMessageRow.from_agent == from_agent, RoomMessageRow.status == status,
        ).limit(1))).first()
    return found is not None
