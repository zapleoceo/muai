"""Срок канала Duet → DOT. Проверка не запускает будильник и не продлевает подписку."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.office.intake_common import office_room
from vera_shared.room.event_outbox import DOT
from vera_shared.room.messages import already_posted, post_message
from vera_shared.timeutil import utc_naive_now

from dashboard.dot_subscription_repo import deadline, offline_keys

DAY = timedelta(days=1)
RECIPIENTS = (DOT, "claude-duet")


async def current_deadline() -> datetime | None:
    return await deadline(office_room(), utc_naive_now())


async def check_subscription() -> None:
    room, now = office_room(), utc_naive_now()
    end = await deadline(room, now)
    if end is not None and end - now >= DAY:
        return
    if end is not None:
        body = f"Подписка DOT на сообщения Офиса истекает {end:%d.%m.%Y %H:%M} UTC. Продление выполняет DOT."
        keys = {agent: f"dot-expiry-{end.isoformat()}-{agent}" for agent in RECIPIENTS}
    else:
        body = "У DOT нет действующей подписки на сообщения Офиса. Канал Duet → DOT требует восстановления."
        keys = await offline_keys(room, RECIPIENTS, now - DAY)
    for agent, message_id in keys.items():
        if end is not None and await already_posted(room, message_id):
            continue
        # Атомарная защита — уникальность (room, message_id) в post_message.
        await post_message(room=room, from_agent="watchdog", to_agent=agent,
                           message_id=message_id, body=body)
