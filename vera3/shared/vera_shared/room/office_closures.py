"""Закрытые карточки Офиса → исходящие владельцу: его поручения отдельно, остальное утренней сводкой."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.receipt_text import brief
from vera_shared.office.owner_task import OWNER, owner_words
from vera_shared.office.waiting_cards import shown_title
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic, digest_time, last_morning
from vera_shared.room.office_notice import ORDINARY, digest_ready
from vera_shared.room.personal import is_personal
from vera_shared.voice_help.policy import help_task_id

ROOM = "main"
MARK = "owner_mail_mark"  # started: первый запуск этих правил, читает миграция 144; failures: курсор событий
PER_PASS = 50
PER_MESSAGE = 25  # строк в одном сообщении сводки
SETTLE = timedelta(seconds=5)  # вопрос по остановленной карточке задают следом: тогда придёт только он
LATE = timedelta(hours=1)  # номер события выдаётся до фиксации транзакции: столько ждём её соседей с меньшим номером
FAILED = ("blocked", "cancelled")
#: Внутренняя метка в начале названия: «F5: …», «PRM-15 · …», «[R3] …»; номер входящего в конце.
_LABEL = re.compile(r"^(?:\[[A-ZА-Я]{1,6}-?\d+[a-zа-я]?\]\s*|[A-ZА-Я]{1,6}-?\d+[a-zа-я]?\s*[:·—]\s*)+|\s*·\s*№\d+$")


@dataclass(frozen=True)
class Card:
    task_id: str
    words: str
    reason: str = ""


Render = Callable[[Card], str]


def plain_title(task: Task) -> str:
    if is_personal(task):
        return "Личная задача"
    title = shown_title(task)
    return _LABEL.sub("", title).strip() or title


async def mark_started(now: datetime) -> None:
    """Граница накопленного: всё, что закрыли раньше, миграция 144 закроет без отправки."""
    async with get_session() as db:
        if await db.get(Item, (MARK, "started")) is None:
            db.add(Item(kind=MARK, id="started", body={"at": now.isoformat()}))


async def _closed(db: AsyncSession, state: str, since: datetime, before: datetime,
                  limit: int) -> list[tuple[int, Card, Task]]:
    rows = (await db.execute(text("""
        SELECT n.event_id, n.task_id, e.data->>'owner_result' FROM office_notice n
          JOIN room_task_events e ON e.id=n.event_id
          JOIN room_tasks t ON t.task_id=n.task_id AND t.room=e.room
         WHERE n.state=:state AND t.status='done' AND e.at>=:since AND e.at<:before
           AND e.room='main' AND e.kind='done' AND e.task_id=n.task_id
           """ + ORDINARY + """
         ORDER BY n.event_id LIMIT :limit FOR UPDATE OF n SKIP LOCKED
    """), {"state": state, "since": since.astimezone(UTC).replace(tzinfo=None), "before": before,
           "limit": limit})).all()
    found = []
    for event_id, task_id, result in rows:
        task = await db.get(Task, (ROOM, task_id))
        assert task is not None  # joined above
        found.append((event_id, Card(task_id, result or plain_title(task)), task))
    return found


async def _queued(db: AsyncSession, events: list[int], key: str) -> None:
    await db.execute(text("UPDATE office_notice SET state='queued',mail_key=:key WHERE event_id=ANY(:ids)"),
                     {"key": key, "ids": events})


async def sort_closures(since: datetime, now: datetime, render: Render) -> int:
    """Поручение владельца уходит отдельным сообщением, остальное ждёт сводки."""
    async with get_session() as db:
        if not await digest_ready(db):
            return 0
        rows = await _closed(db, "pending", since, now + timedelta(minutes=1), PER_PASS)
        for event_id, card, task in rows:
            if await owner_words(db, task):
                key = f"closure:{event_id}"
                await box.post(db, key, Topic.ORDER_DONE, render(card), now, task_id=card.task_id)
                await _queued(db, [event_id], key)
            else:
                await db.execute(text("UPDATE office_notice SET state='digest' WHERE event_id=:id"), {"id": event_id})
        return len(rows)


async def post_digest(since: datetime, now: datetime, render: Callable[[list[Card]], str]) -> int:
    """Закрытое до 08:00, по строке на карточку. Собирается по расписанию сводок."""
    if not digest_time(now):
        return 0
    async with get_session() as db:
        if not await digest_ready(db):
            return 0
        rows = await _closed(db, "digest", since, last_morning(now), PER_MESSAGE)
        if rows:
            key = f"digest:{rows[0][0]}"
            await box.post(db, key, Topic.CLOSURE, render([card for _, card, _ in rows]), now)
            await _queued(db, [event_id for event_id, _, _ in rows], key)
        return len(rows)


async def post_failures(now: datetime, render: Callable[[Card, str], str]) -> int:
    """Поручение владельца остановилось или его отменил не он. Голосовые просьбы отвечают сами."""
    async with get_session() as db:
        mark = await db.get(Item, (MARK, "failures"), with_for_update=True)
        if mark is None:  # прежние сбои не рассылаются
            db.add(Item(kind=MARK, id="failures", body={"event": await db.scalar(select(func.max(Event.id))) or 0}))
            return 0
        seen = {int(key): at for key, at in mark.body.get("seen", {}).items()}
        rows = (await db.scalars(select(Event).where(
            Event.id > mark.body["event"], Event.id.not_in(seen), Event.room == ROOM, Event.kind.in_(FAILED),
            Event.at <= now - SETTLE,
            or_(Event.agent.is_(None), Event.agent != OWNER), Event.task_id.not_like(help_task_id("%")),
        ).order_by(Event.id).limit(PER_PASS))).all()
        posted = 0
        for event in rows:
            task = await db.get(Task, (ROOM, event.task_id))
            # An open question already asks the owner for what is missing.
            asked = await db.scalar(select(exists().where(
                Question.room == ROOM, Question.task_id == event.task_id, Question.status == "open")))
            if task is not None and task.status == event.kind and not asked and await owner_words(db, task):
                reason = "" if is_personal(task) else brief(task.note or (event.data or {}).get("reason"))
                posted += await box.post(db, f"failed:{event.id}", Topic.ORDER_FAILED,
                                         render(Card(task.task_id, plain_title(task), reason), event.kind), now,
                                         task_id=task.task_id)
            seen[event.id] = event.at.isoformat()
        # The cursor passes an event only when no older one can still be committed.
        old = {key for key, at in seen.items() if at <= (now - LATE).isoformat()}
        if rows or old:
            mark.body = {"event": max(old, default=mark.body["event"]),
                         "seen": {str(key): at for key, at in seen.items() if key not in old}}
        return posted
