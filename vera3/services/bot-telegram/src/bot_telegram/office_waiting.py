"""One Telegram message to the owner about Office cards that nobody takes."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from html import escape
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.control import OFFICE_WAITING_SIGNAL, get_control
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.waiting_cards import NO_QUOTA, WaitingCard, waiting_cards
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import humanize
from vera_shared.room.office_report import task_link
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.stall_rules import short
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import owner_local, utc_naive_now
from vera_shared.voice_help.delivery_claim import classify_send_error

from bot_telegram.message_style import card as styled
from bot_telegram.message_style import link

log = logging.getLogger(__name__)
KIND = "office_tg_waiting"
# Also the pause before the very first message, so that the pool can take the old cards.
INTERVAL = timedelta(hours=2)
DAY = range(8, 22)  # owner's local hours
SHOWN = 5
PASS_S = 300
Send = Callable[[str, str], Awaitable[int]]


def _message(cards: list[WaitingCard], room: str, now: datetime) -> tuple[str, str]:
    """HTML with links and the same text without them. Private cards are only counted."""
    named = [card for card in cards if not card.private]
    headline = f"Никто не берёт задачи Офиса: {len(cards)}"
    html, plain = [styled(headline), ""], [headline, ""]
    for card in named[:SHOWN]:
        title = short(redact_view(card.title), 84)
        tail = f" (ждёт {humanize(now - card.since)}{', ' + card.reason if card.reason else ''})"
        html.append(f"• {link(title, task_link(card.task_id, room))}{escape(tail, quote=False)}")
        plain.append(f"• {title}{tail}")
    rest = []
    if len(named) > SHOWN:
        rest.append(f"Ещё задач: {len(named) - SHOWN}")
    if private := len(cards) - len(named):
        rest.append(f"Личных и семейных: {private}. Их берут только Дуэт и DOT")
    rest += ["", "Что можно сделать: откройте Claude или Codex и подключите к Офису. "
             "Офис и сам продолжает искать исполнителя."]
    return "\n".join(html + rest), "\n".join(plain + rest)


def awake(now: datetime) -> bool:
    return owner_local(now).hour in DAY


def _general(state: dict[str, Any], now: datetime) -> bool:
    """Between general messages only the self-pickup projects speak up, see SELF_PICKUP_AFTER."""
    if state["state"] == "rejected":
        return now >= datetime.fromisoformat(state["retry_at"])
    return now - datetime.fromisoformat(state["at"]) >= INTERVAL


async def _mark_card(db: AsyncSession, room: str, card: WaitingCard) -> None:
    """The reason stays on the card, once for each free period even if the message is sent again."""
    if await db.scalar(select(Event.id).where(
            Event.room == room, Event.task_id == card.task_id, Event.fencing_token == card.fence,
            Event.kind == "watchdog_action", Event.data["action"].as_string() == "no_quota").limit(1)):
        return
    await record_event(db, room=room, task_id=card.task_id, kind="watchdog_action", agent="watchdog",
                       source_kind=SERVICE, fencing_token=card.fence, data={"action": "no_quota"},
                       text=f"Карточку никто не берёт: {NO_QUOTA}. Нужен свежий паспорт с лимитами")


async def _claim(now: datetime) -> tuple[str, str] | None:
    """Mark the cards as announced before sending. An unknown outcome is never repeated."""
    room = office_room()
    async with get_session() as db:
        item = await db.get(Item, (KIND, room), with_for_update=True)
        if item is None:
            db.add(Item(kind=KIND, id=room, body={"state": "started", "at": now.isoformat(), "cards": {}}))
            return None
        general = _general(item.body, now)
        if not awake(now) or item.body["state"] == "rejected" and not general:
            return None
        told, cursor = item.body["cards"], "after" if general else "quick_after"
        fresh, after = await waiting_cards(db, room, now, told=told, after=item.body.get(cursor, ""),
                                           self_pickup_only=not general)
        if not fresh:
            if after != item.body.get(cursor, ""):
                item.body = {**item.body, cursor: after}
            return None
        unfinished = set(await db.scalars(select(Task.task_id).where(
            Task.room == room, Task.task_id.in_(list(told)), Task.status.not_in(("done", "cancelled")))))
        told = {key: fence for key, fence in told.items() if key in unfinished}
        item.body = {**item.body, "state": "sending", cursor: after,
                     "at": now.isoformat() if general else item.body["at"],
                     "attempts": item.body.get("attempts", 0) + 1, "before": told,
                     "cards": told | {card.task_id: card.fence for card in fresh}}
        for card in fresh:
            if card.reason == NO_QUOTA:
                await _mark_card(db, room, card)
        return _message(fresh, room, now)


async def _settle(receipt: int | None, error: Exception | None, now: datetime) -> None:
    async with get_session() as db:
        item = await db.get(Item, (KIND, office_room()), with_for_update=True)
        if not item or item.body["state"] != "sending":
            return
        body = {key: value for key, value in item.body.items() if key != "before"}
        if type(receipt) is int and receipt > 0:
            item.body = {**body, "state": "sent", "message_id": receipt, "attempts": 0}
        elif error is not None and classify_send_error(error) == "error":
            delay = max(getattr(error, "retry_after", 0), 60 * 2 ** min(6, body["attempts"] - 1))
            item.body = {**body, "state": "rejected", "cards": item.body["before"],
                         "retry_at": (now + timedelta(seconds=delay)).isoformat()}
        else:
            item.body = {**body, "state": "unknown", "attempts": 0}


async def send_waiting(send: Send, now: datetime) -> bool:
    if await get_control(OFFICE_WAITING_SIGNAL, "1") == "0":
        return False
    message = await _claim(now)
    if message is None:
        return False
    try:
        receipt = await send(*message)
    except Exception as exc:
        log.warning("Office waiting signal failed: %s", type(exc).__name__)
        await _settle(None, exc, now)
    else:
        await _settle(receipt, None, now)
    return True


async def waiting_loop(send: Send) -> None:
    while True:
        try:
            await send_waiting(send, utc_naive_now())
        except Exception as exc:
            log.warning("Office waiting pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
