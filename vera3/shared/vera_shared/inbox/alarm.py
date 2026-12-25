"""One Telegram notice per alarm, with bounded source-derived context rather than message text."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.owner_actions import LOGIN_SYSTEMS

KIND = "inbox_alarm"
ATTEMPTS = 6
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


async def raise_alarm(db: AsyncSession, event_id: int, *, channel: str, system: str | None = None,
                      action: str | None = None, task_id: str | None = None, description: str = "",
                      urgent: bool = False) -> bool:
    """Commit with the decision of the caller. False: this event has already raised its alarm."""
    title = f"{system}: {ACTION_NAMES.get(action or '', 'уведомление безопасности')}" if system else channel
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = await db.scalar(insert(Item).values(kind=KIND, id=str(event_id), body={
        "state": "pending", "title": title, "task_id": task_id, "attempts": 0, "login": system in LOGIN_SYSTEMS,
        "description": description[:240], "urgent": urgent,
    }).on_conflict_do_nothing(index_elements=["kind", "id"]).returning(Item.id))
    return made is not None


async def claim_alarm(now: datetime) -> Alarm | None:
    """Mark as sending before the network call. A lost outcome is never sent twice."""
    body = Item.body
    async with get_session() as db:
        item = await db.scalar(select(Item).where(
            Item.kind == KIND, or_(body["state"].as_string() == "pending",
                                   (body["state"].as_string() == "rejected")
                                   & (body["retry_at"].as_string() <= now.isoformat())),
        ).order_by(Item.id).limit(1).with_for_update(skip_locked=True))
        if item is None:
            return None
        item.body = {**item.body, "state": "sending", "attempts": item.body["attempts"] + 1, "at": now.isoformat()}
        return Alarm(int(item.id), item.body["title"], item.body["task_id"], item.body.get("login") is True,
                     item.body.get("description") or "", item.body.get("urgent") is True)


async def alarm_event(message_id: int) -> int | None:
    """The event of the alarm sent as this Telegram message."""
    async with get_session() as db:
        found = await db.scalar(select(Item.id).where(
            Item.kind == KIND, Item.body["message_id"].as_integer() == message_id).limit(1))
        return int(found) if found else None


async def settle_alarm(event_id: int, state: str, now: datetime, *, receipt: int | None = None,
                       retry_after: int = 0) -> None:
    """`rejected` means Telegram surely did not deliver, so a later retry cannot make a duplicate."""
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(event_id)), with_for_update=True)
        if item is None or item.body["state"] != "sending":
            return
        body = {**item.body, "state": state, "message_id": receipt}
        if state == "rejected":
            if body["attempts"] >= ATTEMPTS:
                body["state"] = "failed"
            else:
                delay = max(retry_after, 15 * 2 ** (body["attempts"] - 1))
                body["retry_at"] = (now + timedelta(seconds=delay)).isoformat()
        item.body = body
