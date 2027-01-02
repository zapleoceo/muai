"""Отметки облачных запусков: одна попытка на карточку и один запуск одновременно."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import cloud_quota
from vera_shared.office.cloud_launchers import CLOUD_AGENTS
from vera_shared.office.cloud_marks import FAILED, KIND, due_at, slots, taken
from vera_shared.office.dispatch.offers_repo import can_receive_offer
from vera_shared.office.dispatch.retry_repo import free_brokers
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.pm_estimates import shown_estimate
from vera_shared.office.pm_model_fit import WEAKER, model_fit
from vera_shared.office.pm_owner_choice import CHOOSING, ISSUED, owner_assigned, policy_for
from vera_shared.room.claim_gate import broker_run_refusal
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

AUTHOR = "vera"
CLOUD_OFFER = "claude-cloud"  # правила выдачи у всех облаков одни, подписка выбирается позже
_ONE_LAUNCH = 0x636C6F7564  # замок «один запуск одновременно» на все процессы mcp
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
    """A free eligible server executor gets the card before a cloud launch, unless the cloud goes first."""
    if slots():
        return False
    free = await free_brokers(s, task.project, now)
    return bool(free)


async def _marks(s: AsyncSession, room: str, *, unchecked: bool = False) -> list[Item]:
    query = select(Item).where(Item.kind == KIND, Item.body["room"].as_string() == room)
    if unchecked:
        query = query.where(Item.body["checked"].as_boolean().is_(False))
    return list(await s.scalars(query))


async def _waiting(s: AsyncSession, room: str) -> bool:
    now, limit = utc_naive_now(), slots()
    waiting = [mark for mark in await _marks(s, room, unchecked=True)
               if now < due_at(mark) and not await taken(s, mark)]
    if not limit or any(mark.body["state"] in FAILED for mark in waiting):
        return bool(waiting)
    working = await s.scalar(select(func.count()).select_from(Task).where(
        Task.room == room, Task.lease_holder.in_(CLOUD_AGENTS), Task.lease_until > now))
    return len(waiting) + (working or 0) >= limit


async def launch_waiting(room: str) -> bool:
    """Свободного места в облаке нет или прошлый запуск не удался: следующий только после взятия или срока."""
    async with get_session() as s:
        return await _waiting(s, room)


async def _least_used(s: AsyncSession, room: str, launchers: list[str]) -> str:
    """Подписки по очереди: та, что запускалась раньше всех."""
    last = {name: "" for name in launchers}
    for mark in await _marks(s, room):
        name = mark.body.get("launcher")
        if name in last:
            last[name] = max(last[name], mark.body["at"])
    return min(launchers, key=lambda name: last[name])


async def _tell_no_estimate(s: AsyncSession, task: Task) -> None:
    """Причина отказа видна в журнале карточки, один раз."""
    if await s.scalar(select(Event.id).where(
            Event.room == task.room, Event.task_id == task.task_id,
            Event.data["action"].as_string() == KIND, Event.data["state"].as_string() == "no_estimate").limit(1)):
        return
    await record_event(s, room=task.room, task_id=task.task_id, kind="progress", agent=AUTHOR,
                       text="Облако карточку не берёт: PM не записал оценку работы.",
                       data={"action": KIND, "state": "no_estimate"}, source_kind="service")
    await s.commit()


async def reserve(room: str, task_id: str, launchers: list[str]) -> str | None:
    """Имя подписки, которой достался запуск, или None."""
    async with get_session() as s:
        if s.get_bind().dialect.name == "postgresql":
            await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ONE_LAUNCH})
        if await _waiting(s, room):
            return None
        task = await _locked(s, room, task_id)
        now = utc_naive_now()
        if (task is None
                or task.responsible not in {None, "PM", *DISPATCHERS}
                or await s.get(Item, (KIND, task_id))
                or await owner_assigned(s, task)):
            return None
        policy = await policy_for(s, task)
        if not policy or policy.get("stage") not in (CHOOSING, ISSUED):
            return None
        if not shown_estimate(policy):
            await _tell_no_estimate(s, task)
            return None
        if (await broker_run_refusal(s, task)
                or not await can_receive_offer(s, task, now, CLOUD_OFFER)
                or await _server_takes(s, task, now)):
            return None
        # имя запуска называет его модель: «Claude Opus», «Claude Sonnet»
        fit = {name: model_fit(name, policy.get("models") or ()) for name in launchers
               if not await cloud_quota.spent(s, room, name, now)}
        able = [name for name in fit if fit[name] != WEAKER and fit[name] == min(fit.values())]
        if not able:
            return None
        name = await _least_used(s, room, able)
        event = await record_event(
            s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
            text="Запускаем облачную сессию «" + name + "», один раз.",
            data={"action": KIND, "state": "reserved", "launcher": name}, source_kind="service")
        s.add(Item(kind=KIND, id=task_id, body={
            "room": room, "at": now.isoformat(), "state": "reserved", "checked": False,
            "event_id": event.id, "launcher": name,
        }))
        await s.commit()
        return name


async def outcome(room: str, task_id: str, state: str, session: str | None = None,
                  link: str | None = None) -> None:
    phrases = {
        "accepted": "Облачный вызов принят; ждём взятия карточки через Офис.",
        "refused": "Облачный вызов отклонён. Карточка остаётся в общей очереди; повтора нет.",
        "unknown": "Результат облачного вызова неизвестен. Карточка в общей очереди; повтора нет.",
    }
    async with get_session() as s:
        await _locked(s, room, task_id)
        mark = await s.get(Item, (KIND, task_id))
        mark.body = {**mark.body, "state": state, "session": session}
        await record_event(s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
                           text=phrases[state] + (f" Сессия: {link}" if link else ""),
                           data={"action": KIND, "state": state, "session": session},
                           source_kind="service")
        await s.commit()


async def expire(room: str) -> None:
    async with get_session() as s:
        now = utc_naive_now()
        due = [mark.id for mark in await _marks(s, room, unchecked=True) if due_at(mark) <= now]
    for task_id in due:
        async with get_session() as s:
            task = await _locked(s, room, task_id)
            mark = await s.get(Item, (KIND, task_id), populate_existing=True)
            if mark is None or mark.body.get("checked"):
                continue
            mark.body = {**mark.body, "checked": True}
            if task and task.status == "open" and not await taken(s, mark):
                await record_event(
                    s, room=room, task_id=task_id, kind="progress", agent=AUTHOR,
                    text="За 10 минут облачная сессия карточку не взяла: " + WHY[mark.body["state"]]
                         + ". Карточка остаётся в общей очереди, повтора нет.",
                    data={"action": KIND, "state": "not_claimed"}, source_kind="service")
            await s.commit()
