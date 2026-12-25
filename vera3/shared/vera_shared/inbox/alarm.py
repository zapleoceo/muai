"""One Telegram notice per alarm, with bounded source-derived context rather than message text."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import Select, select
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
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
KIND = "inbox_alarm"
MAIL = "alarm:"  # key of the outgoing message, then the event
URGENT_WINDOW = timedelta(hours=1)  # urgent inputs of one conversation go into one message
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
    urgent: bool = False  # not a threat, but it does not wait
    more: tuple[int, ...] = ()  # later urgent inputs of the same conversation


Render = Callable[[Alarm], tuple[str, str]]
Edit = Callable[[int, str], Awaitable[None]]


async def raise_alarm(db: AsyncSession, event_id: int, *, channel: str, system: str | None = None,
                      action: str | None = None, task_id: str | None = None, description: str = "",
                      urgent: bool = False, talk: str = "", text: str = "") -> bool:
    """Commit with the decision of the caller. False: this event has already raised its alarm."""
    title = f"{system}: {ACTION_NAMES.get(action or '', 'уведомление безопасности')}" if system else channel
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = await db.scalar(insert(Item).values(kind=KIND, id=str(event_id), body={
        "state": "pending", "title": title, "task_id": task_id, "attempts": 0, "login": system in LOGIN_SYSTEMS,
        "description": description[:240], "urgent": urgent,
        "talk": talk, "text": text, "raised_at": utc_naive_now().isoformat(),
    }).on_conflict_do_nothing(index_elements=["kind", "id"]).returning(Item.id))
    return made is not None


async def already_raised(db: AsyncSession, talk: str, text: str) -> bool:
    """Whether the owner has just got a notice about the same message (`talk` and `text` are digests)."""
    return await db.scalar(select(Item.id).where(
        Item.kind == KIND, Item.body["talk"].as_string() == talk, Item.body["text"].as_string() == text,
        Item.body["raised_at"].as_string() >= (utc_naive_now() - URGENT_WINDOW).isoformat()).limit(1)) is not None


def _alarm(item: Item) -> Alarm:
    body = item.body
    return Alarm(int(item.id), body["title"], body["task_id"], body.get("login") is True,
                 body.get("description") or "", body.get("urgent") is True, tuple(body.get("more") or ()))


def _waiting() -> Select[tuple[Item]]:
    return select(Item).where(Item.kind == KIND, Item.body["state"].as_string().in_(("pending", "rejected"))
                              ).order_by(Item.id).limit(1)


async def _append(now: datetime, render: Render, edit: Edit) -> bool:
    """Add the next urgent input to the notice its conversation already has. False: it needs its own message."""
    async with get_session() as db:
        item = await db.scalar(_waiting())
        if item is None or not item.body.get("urgent") or not item.body.get("talk"):
            return False
        head = await db.scalar(select(Item).where(
            Item.kind == KIND, Item.id != item.id, Item.body["state"].as_string() == "mailed",
            Item.body["urgent"].as_boolean(), Item.body["talk"].as_string() == item.body["talk"],
            Item.body["raised_at"].as_string() >= (now - URGENT_WINDOW).isoformat(),
        ).order_by(Item.body["raised_at"].as_string().desc()).limit(1))
        mail = await db.get(Item, (box.KIND, f"{MAIL}{head.id}")) if head else None
        if head is None or mail is None or mail.body["state"] != "sent" or not mail.body.get("message_id"):
            return False
        more = [*(head.body.get("more") or ()), int(item.id)]
        shown, key, addition = replace(_alarm(head), more=tuple(more)), head.id, item.id
        message_id = mail.body["message_id"]
    try:
        await edit(message_id, render(shown)[0])
    except Exception as exc:  # a second message is better than a lost one
        log.warning("urgent notice was not extended: %s", type(exc).__name__)
        return False
    async with get_session() as db:
        head, item = await db.get(Item, (KIND, key)), await db.get(Item, (KIND, addition))
        if head and item:
            head.body = {**head.body, "more": more}
            item.body = {**item.body, "state": "added", "at": now.isoformat()}
    return True


async def mail_alarm(now: datetime, render: Render, edit: Edit | None = None) -> bool:
    """Hand the next alarm over to the outgoing mail of the owner. `render` gives HTML and plain text."""
    if edit and await _append(now, render, edit):
        return True
    async with get_session() as db:
        item = await db.scalar(_waiting().with_for_update(skip_locked=True))
        if item is None:
            return False
        html, plain = render(_alarm(item))
        item.body = {**item.body, "state": "mailed", "at": now.isoformat()}
        await box.post(db, f"{MAIL}{item.id}", Topic.ALARM, html, now, plain=plain)
        return True


async def undelivered_alarms(now: datetime) -> list[Alarm]:
    """Alarms Telegram has not confirmed for a day, until the owner or the card settles them."""
    keys = [key.removeprefix(MAIL) for key in await box.undelivered(Topic.ALARM, now)]
    settled = await expected_events([int(key) for key in keys])
    found = []
    async with get_session() as db:
        for key in keys:
            item = await db.get(Item, (KIND, key))
            if item is None or int(key) in settled:
                continue
            task = await db.get(RoomTaskRow, (office_room(), item.body["task_id"] or ""))
            if task is None or task.status not in ("done", "cancelled"):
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
