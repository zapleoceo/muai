"""Срок канала Duet → DOT. Проверка не запускает будильник и не продлевает подписку."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.office.intake_common import office_room
from vera_shared.room.event_outbox import DOT
from vera_shared.room.messages import post_message
from vera_shared.timeutil import utc_naive_now

from dashboard.dot_subscription_repo import deadline, recipients_since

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
        key = f"dot-expiry-{end.isoformat()}"
    else:
        body = "У DOT нет действующей подписки на сообщения Офиса. Канал Duet → DOT требует восстановления."
        key = f"dot-offline-{now.date()}"
    # Ключ на каждого адресата защищает от гонки двух сторожей и частичной отправки.
    # У тревоги ключ меняется в полночь, поэтому проверяем и предыдущие полные 24 часа.
    keys = {f"{key}-{agent}": agent for agent in RECIPIENTS}
    recent = set(keys)
    if end is None:
        recent.update(f"dot-offline-{(now - DAY).date()}-{agent}" for agent in RECIPIENTS)
    sent = await recipients_since(room, recent, now - DAY)
    for message_id, agent in keys.items():
        if agent not in sent:
            await post_message(room=room, from_agent="watchdog", to_agent=agent,
                               message_id=message_id, body=body)
