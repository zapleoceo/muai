"""Ask the Office for help before escalating unattended cards to the owner."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from hashlib import sha256
from html import escape
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.control import OFFICE_WAITING_SIGNAL, get_control
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.waiting_cards import WaitingCard, waiting_cards
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic, digest_time
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import humanize
from vera_shared.room.messages import add_message
from vera_shared.room.office_report import task_link
from vera_shared.room.stall_rules import short
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import card as styled
from bot_telegram.message_style import link

log = logging.getLogger(__name__)
KIND = "office_tg_waiting"
# Also the pause before the very first message, so that the pool can take the old cards.
INTERVAL = timedelta(hours=2)
GRACE = timedelta(minutes=30)
SHOWN = 5
PASS_S = 300


def _message(cards: list[WaitingCard], room: str, now: datetime) -> tuple[str, str]:
    """HTML with links and the same text without them. Private cards do not come here."""
    headline = f"Никто не берёт задачи Офиса: {len(cards)}"
    html, plain = [styled(headline), ""], [headline, ""]
    for card in cards[:SHOWN]:
        title = short(redact_view(card.title), 84)
        tail = f" (ждёт {humanize(now - card.since)}{', ' + card.reason if card.reason else ''})"
        html.append(f"• {link(title, task_link(card.task_id, room))}{escape(tail, quote=False)}")
        plain.append(f"• {title}{tail}")
    rest = []
    if len(cards) > SHOWN:
        rest.append(f"Ещё задач: {len(cards) - SHOWN}")
    rest += ["", "Офис продолжает искать исполнителя. Действий от вас не требуется."]
    return "\n".join(html + rest), "\n".join(plain + rest)


def _general(state: dict[str, Any], now: datetime) -> bool:
    """Between general messages only the self-pickup projects speak up, see SELF_PICKUP_AFTER."""
    return now - datetime.fromisoformat(state["at"]) >= INTERVAL


async def _remind_condition_owner(db: AsyncSession, room: str, card: WaitingCard, now: datetime) -> None:
    if card.private or card.external_wait is None:
        return
    event, recipient, due = card.external_wait
    if due > now:
        return
    message_id = f"office-external-wait:{event}"
    if await db.scalar(select(Message.id).where(Message.room == room, Message.message_id == message_id)):
        return
    await add_message(db, room=room, message_id=message_id, from_agent="watchdog",
                      task_id=card.task_id, to_agent=recipient, status="request",
                      body="Срок контроля истёк. Подтверди выполнение внешнего условия или обнови ожидание.")


async def _escalations(db: AsyncSession, item: Item, cards: list[WaitingCard],
                       now: datetime) -> list[WaitingCard]:
    """The Room requests and their deadline commit together under the existing state lock."""
    pending = dict(item.body.get("pending", {}))
    due = []
    for card in cards:
        key = sha256(f"{card.task_id}:{card.fence}:{card.since.isoformat()}".encode()).hexdigest()
        previous = pending.get(card.task_id)
        if previous and previous["key"] == key:
            if now >= datetime.fromisoformat(previous["due"]):
                due.append(card)
                del pending[card.task_id]
            continue
        for recipient in ("dot", "claude-duet"):
            mid = f"waiting-review:{key}:{recipient}"
            if not await db.scalar(select(Message.id).where(Message.room == item.id, Message.message_id == mid)):
                await add_message(db, room=item.id, message_id=mid, from_agent="watchdog",
                                  task_id=card.task_id, to_agent=recipient, status="request",
                                  body="Задачу никто не берёт. DOT и Дуэт, проверьте причину, договоритесь, "
                                       "кто продолжит, и запишите следующий шаг в карточке. Не дублируйте работу.")
        pending[card.task_id] = {"key": key, "due": (now + GRACE).isoformat()}
    if pending:
        live = set(await db.scalars(select(Task.task_id).where(
            Task.room == item.id, Task.task_id.in_(list(pending)), Task.status.not_in(FINAL_STATUSES))))
        pending = {key: value for key, value in pending.items() if key in live}
    if pending != item.body.get("pending", {}):
        item.body = {**item.body, "pending": pending}
    return due


async def _announce(now: datetime) -> bool:
    """The cards are marked as announced together with the message about them."""
    room = office_room()
    async with get_session() as db:
        item = await db.get(Item, (KIND, room), with_for_update=True)
        if item is None:
            db.add(Item(kind=KIND, id=room, body={"state": "started", "at": now.isoformat(), "cards": {}}))
            return False
        if not digest_time(now):  # a list on a schedule, composed fresh in the morning
            return False
        general = _general(item.body, now)
        told, cursor = item.body["cards"], "after" if general else "quick_after"
        fresh, after = await waiting_cards(db, room, now, told=told, after=item.body.get(cursor, ""),
                                           self_pickup_only=not general)
        for card in fresh:
            if card.external_wait:
                await _remind_condition_owner(db, room, card, now)
        # Personal cards have their own line, see dashboard.personal_watch.
        fresh = [card for card in fresh if card.external_wait is None and not card.private]
        fresh = await _escalations(db, item, fresh, now)
        if not fresh:
            if after != item.body.get(cursor, ""):
                item.body = {**item.body, cursor: after}
            return False
        unfinished = set(await db.scalars(select(Task.task_id).where(
            Task.room == room, Task.task_id.in_(list(told)), Task.status.not_in(FINAL_STATUSES))))
        told = {key: fence for key, fence in told.items() if key in unfinished}
        item.body = {**item.body, "state": "sent", cursor: after,
                     "at": now.isoformat() if general else item.body["at"],
                     "cards": told | {card.task_id: card.fence for card in fresh}}
        html, plain = _message(fresh, room, now)
        return await box.post(db, f"waiting:{room}:{now.isoformat()}", Topic.WAITING_CARDS, html, now, plain=plain)


async def post_waiting(now: datetime) -> bool:
    if await get_control(OFFICE_WAITING_SIGNAL, "1") == "0":
        return False
    return await _announce(now)


async def waiting_loop() -> None:
    while True:
        try:
            await post_waiting(utc_naive_now())
        except Exception as exc:  # noqa: BLE001 - isolate each pass without logging message contents
            log.warning("Office waiting pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
