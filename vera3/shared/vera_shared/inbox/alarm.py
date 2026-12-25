"""One Telegram notice per alarm, with bounded source-derived context rather than message text."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.owner_actions import LOGIN_SYSTEMS, expected_events
from vera_shared.office.intake_common import office_room
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic

KIND = "inbox_alarm"
MAIL = "alarm:"  # key of the outgoing message, then the event
# Names for owner_actions.ACTIONS in the message to the owner.
ACTION_NAMES = {
    "api_key_created": "создан API-ключ", "api_settings_changed": "изменены настройки API",
    "withdrawal_whitelist_changed": "изменён белый список вывода", "login_new_device": "вход с нового устройства",
    "password_changed": "изменён пароль", "two_factor_changed": "изменена двухфакторная защита",
    "app_access_granted": "выдан доступ приложению", "withdrawal_requested": "запрошен вывод средств",
}


@dataclass(frozen=True)
class Alarm:
    event_id: int
    title: str
    task_id: str | None
    login: bool = False
    description: str = ""


async def raise_alarm(db: AsyncSession, event_id: int, *, channel: str, system: str | None = None,
                      action: str | None = None, task_id: str | None = None, description: str = "") -> bool:
    """Commit with the decision of the caller. False: this event has already raised its alarm."""
    title = f"{system}: {ACTION_NAMES.get(action or '', 'уведомление безопасности')}" if system else channel
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = await db.scalar(insert(Item).values(kind=KIND, id=str(event_id), body={
        "state": "pending", "title": title, "task_id": task_id, "attempts": 0, "login": system in LOGIN_SYSTEMS,
        "description": description[:240],
    }).on_conflict_do_nothing(index_elements=["kind", "id"]).returning(Item.id))
    return made is not None


async def mail_alarm(now: datetime, render: Callable[[Alarm], tuple[str, str]]) -> bool:
    """Hand the next alarm over to the outgoing mail of the owner. `render` gives HTML and plain text."""
    async with get_session() as db:
        item = await db.scalar(select(Item).where(
            Item.kind == KIND, Item.body["state"].as_string().in_(("pending", "rejected")),
        ).order_by(Item.id).limit(1).with_for_update(skip_locked=True))
        if item is None:
            return False
        html, plain = render(Alarm(int(item.id), item.body["title"], item.body["task_id"],
                                   item.body.get("login") is True, item.body.get("description") or ""))
        item.body = {**item.body, "state": "mailed", "at": now.isoformat()}
        await box.post(db, f"{MAIL}{item.id}", Topic.ALARM, html, now, plain=plain)
        return True


async def _card_closed(db: AsyncSession, item: Item) -> bool:
    task = await db.get(RoomTaskRow, (office_room(), item.body["task_id"] or ""))
    return task is not None and task.status in ("done", "cancelled")


async def stop_settled(now: datetime) -> None:
    """No more repeats after the owner called the alarm expected or its card is closed.

    A closed card stops only an alarm that may have reached the owner: an agent closes the card, not he."""
    if not (waiting := await box.unsent(Topic.ALARM)):
        return
    expected = await expected_events([int(key.removeprefix(MAIL)) for key in waiting], by_owner=True)
    for key, may_have_come in waiting.items():
        async with get_session() as db:
            item = await db.get(Item, (KIND, key.removeprefix(MAIL)))
            closed = may_have_come and item is not None and await _card_closed(db, item)
        if closed or int(key.removeprefix(MAIL)) in expected:
            await box.drop(key, now, "Карточка закрыта" if closed else "Владелец отметил: это ожидаемо")


async def undelivered_alarms(now: datetime) -> list[Alarm]:
    """Alarms Telegram has not confirmed for a day, until the owner settles them.

    A closed card hides only an alarm that may have reached him."""
    came = await box.unsent(Topic.ALARM)
    keys = [key.removeprefix(MAIL) for key in await box.undelivered(Topic.ALARM, now)]
    settled = await expected_events([int(key) for key in keys])
    found = []
    async with get_session() as db:
        for key in keys:
            item = await db.get(Item, (KIND, key))
            if item is None or int(key) in settled:
                continue
            if not (came.get(MAIL + key) and await _card_closed(db, item)):
                found.append(Alarm(int(key), item.body["title"], item.body["task_id"]))
    return found


async def alarm_event(message_id: int) -> int | None:
    """The event of the alarm sent as this Telegram message."""
    async with get_session() as db:
        if mail := await box.by_message(db, message_id):
            return int(mail[0].removeprefix(MAIL)) if mail[0].startswith(MAIL) else None
        # Alarms sent before the common mail keep the receipt themselves.
        found = await db.scalar(select(Item.id).where(
            Item.kind == KIND, Item.body["message_id"].as_integer() == message_id).limit(1))
        return int(found) if found else None
