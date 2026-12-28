"""Чтение срока канала DOT и уже отправленных напоминаний без адреса и ключа."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room_events import RoomEventSubscriptionRow as Subscription
from vera_shared.room.event_outbox import DOT, MESSAGE_CARRIER, MESSAGE_EVENT


async def deadline(room: str, now: datetime) -> datetime | None:
    # Два способа получать сообщения без task_id, как в event_outbox.enqueue_message_event.
    # В выборке только действующие подписки одного принципала (до 20).
    query = select(Subscription.event_name, Subscription.kinds, Subscription.expires_at).where(
        Subscription.principal == DOT, Subscription.room == room,
        Subscription.event_name.in_((MESSAGE_EVENT, MESSAGE_CARRIER)),
        Subscription.task_id.is_(None), Subscription.status == "active",
        Subscription.expires_at > now)
    async with get_session() as db:
        rows = await db.execute(query)
        return max((end for name, kinds, end in rows
                    if name == MESSAGE_EVENT or MESSAGE_EVENT in kinds), default=None)


async def offline_keys(room: str, agents: tuple[str, ...], since: datetime) -> dict[str, str]:
    # У повторной тревоги только один возможный предшественник для каждого адресата.
    # Два читателя одного состояния получат один ключ даже по разные стороны полуночи.
    last = select(func.max(Message.id)).where(
        Message.room == room, Message.from_agent == "watchdog", Message.to_agent.in_(agents),
        Message.message_id.startswith("dot-offline-")).group_by(Message.to_agent)
    async with get_session() as db:
        rows = await db.execute(select(Message.to_agent, Message.id, Message.created_at).where(
            Message.id.in_(last)))
        previous = {agent: (key, stamp) for agent, key, stamp in rows}
    return {agent: f"dot-offline-{agent}-{previous[agent][0] if agent in previous else 0}"
            for agent in agents if agent not in previous or previous[agent][1] <= since}
