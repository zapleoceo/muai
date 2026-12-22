"""Open Office cards that nobody has taken for too long, with the reason known to the delivery worker."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import device_route, pm_models
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_block import snooze_until
from vera_shared.room.review_guard import under_review
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_queue import _deps_done, _no_live_lease
from vera_shared.voice_help.attest_state import attestation_for

# Three unanswered requests with their pauses take about 20 minutes, a slow retry comes after 3 hours.
# Office gets the time to solve it alone before it disturbs the owner.
URGENT_AFTER, NORMAL_AFTER = timedelta(hours=1), timedelta(hours=4)
_URGENT = 1
# After these the card is free again. Updates of the row do not count: every pickup request makes one.
_FREED = ("claimed", "handoff_accept", "offer_accepted", "released", "lease_expired", "unblocked", "resumed",
          "answered", "ack_answer", "question_closed", "recovered", "start_approved", "wait_resolved")


@dataclass(frozen=True)
class WaitingCard:
    task_id: str
    fence: int  # grows with every lease, so a card that came back has another one
    title: str
    private: bool
    since: datetime
    reason: str | None


async def _available_since(db: AsyncSession, task: Task) -> datetime:
    own = (Event.room == task.room, Event.task_id == task.task_id)
    marks = [task.created_at, task.lease_until, task.waiting_until, await snooze_until(db, task.room, task.task_id),
             await db.scalar(select(func.max(Event.at)).where(*own, or_(
                 Event.kind.in_(_FREED), Event.data["auto_pickup"].as_string().is_not(None))))]
    if task.depends_on:
        marks.append(await db.scalar(select(func.max(Event.at)).where(
            Event.room == task.room, Event.task_id.in_(task.depends_on), Event.kind == "done")))
    return max(mark for mark in marks if mark)


async def _free(db: AsyncSession, task: Task, now: datetime) -> bool:
    """Nothing but the lack of an executor holds this card."""
    if (task.waiting_decision_owner or task.pending_handoff_to or _unconfirmed_voice(task.refs)
            or await attestation_for(db, task.room, task.task_id)
            or await under_review(db, task) or not await _deps_done(db, task)):
        return False
    return await check_new_lease(db, task, now, agent="vera", via="next") is None


async def _reason(db: AsyncSession, task: Task) -> str | None:
    if task.waiting_reason == ASSIGNED and task.responsible:
        return f"назначен {task.responsible}, но задачу не берёт"
    if machine := await device_route.requested_machine(db, task):
        return ("в тексте названы разные устройства, неясно, где выполнять" if machine == "?"
                else f"нужен исполнитель на устройстве {machine}")
    body = Item.body
    ticket = await db.scalar(select(body).where(
        Item.kind == "inbox_delivery", body["room"].as_string() == task.room,
        body["task"].as_string() == task.task_id).order_by(body["at"].as_string().desc()).limit(1)) or {}
    if ticket.get("exhausted") or ticket.get("state") == "escalated":
        return "исполнители не отвечают на запросы"
    if ticket.get("state") == "unroutable":
        return "назначенный исполнитель не подключён к Офису"
    if ticket.get("state") in {"waiting_executor", "waiting_model"}:
        return "нет свободного исполнителя"
    return None


async def waiting_cards(db: AsyncSession, room: str, now: datetime) -> list[WaitingCard]:
    """Urgent cards first, then the longest wait. Work that is run in Jira is left out, as on the stall board."""
    rows = await db.scalars(select(Task).where(
        Task.room == room, Task.status == "open", Task.recovery_hold.is_(False), _no_live_lease(now),
        or_(Task.auto_pickup.is_(True), Task.waiting_reason == ASSIGNED),
        or_(Task.waiting_until.is_(None), Task.waiting_until <= now),
        Task.created_at <= now - URGENT_AFTER).order_by(Task.created_at, Task.task_id))
    projects, found = excluded_projects(), []
    for task in rows.all():
        if off_board(task.task_id, task.project, task.refs, projects) or not await _free(db, task, now):
            continue
        since = await _available_since(db, task)
        if now - since < (URGENT_AFTER if task.priority <= _URGENT else NORMAL_AFTER):
            continue
        found.append((task.priority > _URGENT, since, WaitingCard(
            task.task_id, task.fencing_token, task.title or "Без названия", pm_models.private_project(task.project),
            since, await _reason(db, task))))
    return [card for *_, card in sorted(found, key=lambda entry: entry[:2])]
