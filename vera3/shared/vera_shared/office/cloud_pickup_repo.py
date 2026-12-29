"""Durable cloud launch marks; Room's task lock serializes launch decisions."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import batch_quota
from vera_shared.office.dispatch.offers_repo import can_receive_offer
from vera_shared.office.dispatch.retry_repo import free_brokers
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.pm_estimates import shown_estimate
from vera_shared.office.pm_owner_choice import CHOOSING, ISSUED, owner_assigned, policy_for
from vera_shared.room.claim_gate import broker_run_refusal
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

KIND = "office_cloud_pickup"
CLOUD = "claude-cloud"
AUTHOR = "vera"
SECRET = "office_cloud_claude"
DEADLINE = timedelta(minutes=10)
WHY = {
    "reserved": "сервис перезапустился до ответа на вызов",
    "accepted": "вызов принят, но сессия карточку не взяла",
    "refused": "вызов отклонён",
    "unknown": "ответа на вызов не было",
}


async def candidates(room: str) -> list[str]:
    async with get_session() as s:
        now = utc_naive_now()
        return list(await s.scalars(select(Task.task_id).where(
            Task.room == room, Task.status == "open", Task.auto_pickup.is_(True),
            or_(Task.lease_until.is_(None), Task.lease_until <= now),
            ~exists().where(Item.kind == KIND, Item.id == Task.task_id),
        ).order_by(Task.priority, Task.created_at, Task.task_id)))


async def _server_takes(s: AsyncSession, task: Task, now: datetime) -> bool:
    """A free slot without a rest of the subscription does not count: that executor leaves the card in the queue."""
    free = await free_brokers(s, task.project, now)
    return await batch_quota.first_with_quota(s, (task.room, task.task_id), free) is not None


async def reserve(room: str, task_id: str) -> bool:
    async with get_session() as s:
        task = await _locked(s, room, task_id)
        now = utc_naive_now()
        if (task is None or is_personal(task)
                or task.responsible not in {None, "PM", *DISPATCHERS}
                or await s.get(Item, (KIND, task_id))
                or await owner_assigned(s, task)):
            return False
        policy = await policy_for(s, task)
        if (not policy or policy.get("stage") not in (CHOOSING, ISSUED)
                or not shown_estimate(policy)
                or await broker_run_refusal(s, task)
                or not await can_receive_offer(s, task, now, CLOUD)
                or await _server_takes(s, task, now)):
            return False
        event = await record_event(
            s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
            text="На сервере карточку взять некому. Запускаем облачную сессию, один раз.",
            data={"action": KIND, "state": "reserved"}, source_kind="service")
        s.add(Item(kind=KIND, id=task_id, body={
            "room": room, "at": now.isoformat(), "state": "reserved", "checked": False,
            "event_id": event.id,
        }))
        await s.commit()
        return True


async def outcome(room: str, task_id: str, state: str) -> None:
    phrases = {
        "accepted": "Облачный вызов принят; ждём взятия карточки через Офис.",
        "refused": "Облачный вызов отклонён. Карточка остаётся в общей очереди; повтора нет.",
        "unknown": "Результат облачного вызова неизвестен. Карточка в общей очереди; повтора нет.",
    }
    async with get_session() as s:
        await _locked(s, room, task_id)
        mark = await s.get(Item, (KIND, task_id))
        mark.body = {**mark.body, "state": state}
        await record_event(s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
                           text=phrases[state], data={"action": KIND, "state": state},
                           source_kind="service")
        await s.commit()


async def expire(room: str) -> None:
    async with get_session() as s:
        marks = list(await s.scalars(select(Item).where(
            Item.kind == KIND, Item.body["room"].as_string() == room,
            Item.body["checked"].as_boolean().is_(False))))
        now = utc_naive_now()
        due = [m.id for m in marks
               if datetime.fromisoformat(m.body["at"]) + DEADLINE <= now]
    for task_id in due:
        async with get_session() as s:
            task = await _locked(s, room, task_id)
            mark = await s.get(Item, (KIND, task_id), populate_existing=True)
            if mark is None or mark.body.get("checked"):
                continue
            taken = await s.scalar(select(Event.id).where(
                Event.room == room, Event.task_id == task_id, Event.kind == "claimed",
                Event.id > mark.body["event_id"]).limit(1))
            mark.body = {**mark.body, "checked": True}
            if task and task.status == "open" and not taken:
                await record_event(
                    s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
                    text="За 10 минут облачная сессия карточку не взяла: " + WHY[mark.body["state"]]
                         + ". Карточка остаётся в общей очереди, повтора нет.",
                    data={"action": KIND, "state": "not_claimed"}, source_kind="service")
            await s.commit()
