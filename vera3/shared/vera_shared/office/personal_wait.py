"""Личные карточки, которые никто не взял за время из Пульта. Название идёт только в Telegram владельца."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import personal_keepers, pm_executor_profiles
from vera_shared.office.waiting_cards import _available_since, _free, shown_title
from vera_shared.room.personal import private_recipient
from vera_shared.room.privacy import personal_card
from vera_shared.room.queue_filters import _no_live_lease
from vera_shared.room.task_fields import ASSIGNED

LIMIT = 100  # на карточку несколько запросов


class Untaken(NamedTuple):
    task_id: str
    fence: int  # растёт с каждой арендой: вернувшаяся карточка считается новой
    since: datetime
    title: str


async def untaken(s: AsyncSession, room: str, now: datetime) -> list[Untaken]:
    """Дольше всех ждущие первыми. Карточка с вопросом, ожиданием или передачей ждёт не исполнителя."""
    cut = now - timedelta(minutes=await personal_keepers.wait_minutes(s))
    asked = exists().where(Question.room == Task.room, Question.task_id == Task.task_id, Question.status == "open")
    rows = await s.scalars(select(Task).where(
        Task.room == room, personal_card(Task), Task.status == "open", Task.created_at <= cut,
        _no_live_lease(now), ~asked, Task.recovery_hold.is_(False),
        or_(Task.auto_pickup.is_(True), Task.waiting_reason == ASSIGNED),
        Task.waiting_decision_owner.is_(None), Task.pending_handoff_to.is_(None),
        or_(Task.waiting_until.is_(None), Task.waiting_until <= now)).order_by(Task.created_at).limit(LIMIT))
    found = [Untaken(task.task_id, task.fencing_token, await _available_since(s, task, now), shown_title(task))
             for task in rows if await _free(s, task, now)]
    return sorted((card for card in found if card.since <= cut), key=lambda card: card.since)


async def keepers_here(s: AsyncSession, now: datetime) -> bool:
    """На связи ли хоть одна сессия, которой можно брать личное."""
    known = await pm_executor_profiles.profiles(s, now, unknown=True)
    return any(private_recipient(principal, name) for principal, name, _ in known.values())
