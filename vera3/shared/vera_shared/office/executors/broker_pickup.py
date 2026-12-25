"""Самоподбор серверного исполнителя: та же очередь, что у room_task_next, без офера.

Свободный исполнитель сам берёт следующую подходящую карточку проектов OFFICE_SELF_PICKUP. Под
блокировкой строки действуют те же проверки, что и в office_accept: допуск и доказанный доступ к
проекту, готовность, ёмкость, устройство, личный контур. Вторая сессия ту же строку не получит.
Карточку с незакрытым прогоном берёт тот, кто его ставил: прогон доводится, а не ставится заново.
Почему свободная карточка не подошла, пишет одна строка журнала на каждую смену причины."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import fitness, pm_models
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.batch_quota import Gate
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.accept import ACCEPT_LEASE_S, _check_eligible
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.executors.broker_marks import has_live_mark, open_mark
from vera_shared.office.executors.broker_repo import OfferedTask, Submission, open_submission
from vera_shared.office.executors.broker_reservations import UNGATED, Admission, take_turn
from vera_shared.office.executors.broker_returns import OVER_LIMIT, REWORK_LIMIT, pickup_returns
from vera_shared.office.executors.broker_run_state import LeaseHolder
from vera_shared.office.full_brief import whole_step
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import registry_repo
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import in_self_pickup, is_self_pickup, self_pickup_projects
from vera_shared.room.lease_instances import LeaseIdentity, resolve_instance
from vera_shared.room.personal import private_project
from vera_shared.room.review_guard import review_condition
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import apply_claim
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

#: (исполнитель, комната, карточка) → последняя причина: строка не повторяется каждый такт
_SAID: dict[tuple[str, str, str], str] = {}
SAID_MAX = 5000


@dataclass(frozen=True)
class PickedTask:
    task: OfferedTask
    fencing: int
    prior: Submission | None


async def _granted(s: AsyncSession, room: str, principal: str) -> frozenset[str]:
    """Проекты без допуска отсекаются до карточек: broker-codex в чужую очередь не смотрит."""
    found = set()
    for key in self_pickup_projects():
        if private_project(key):
            continue
        grant = await policy_repo.current_grant(s, room, key)
        if principal in policy_repo.principals_of(grant):
            found.add(key)
    return frozenset(found)


async def still_allowed(who: LeaseHolder, room: str, project: str, access: ProjectAccess) -> bool:
    """Допуск и доказанный доступ к проекту на сейчас: после взятия карточки их могли снять."""
    async with get_session() as s:
        ident = await resolve_instance(s, who.principal, who.instance)
        grant = await policy_repo.current_grant(s, room, project)
        if ident is None or who.principal not in policy_repo.principals_of(grant):
            return False
        verified = await access.verified(ident.instance_id, ident.epoch, datetime.now(UTC),
                                         session=s)
        return project in {project_key_or_none(p) for p in verified}


async def _candidates(s: AsyncSession, room: str, granted: frozenset[str],
                      free: frozenset[str]) -> list[str]:
    task, now = RoomTaskRow, utc_naive_now()
    rows = await s.execute(select(task.task_id, task.project, has_live_mark()).where(
        task.room == room, task.status == "open", task.auto_pickup.is_(True),
        in_self_pickup(task.project), ~review_condition(), task.recovery_hold.is_(False),
        task.pending_handoff_to.is_(None),
        or_(task.lease_until.is_(None), task.lease_until <= now),
        or_(task.waiting_until.is_(None), task.waiting_until <= now),
    ).order_by(task.priority, task.created_at, task.task_id))
    # каталог проекта может быть занят прежним прогоном самой карточки: её это не останавливает
    return [key for key, project, open_run in rows
            if (name := project_key_or_none(project)) in granted and (open_run or name in free)]


def _one_line(text: object) -> str:
    return " ".join(str(text).split())[:300]


async def _unsuited(s: AsyncSession, task: RoomTaskRow, who: LeaseHolder, ident: LeaseIdentity,
                    free: frozenset[str], access: ProjectAccess, room: Admission) -> str | None:
    """Почему эта свободная карточка не подходит исполнителю сейчас; None — подходит."""
    await hold_policy(s, exclusive=False)
    executor = await registry_repo.executor_for_update(s, ident.instance_id)
    now = utc_naive_now()  # после блокировок: ожидание лока могло быть долгим
    if executor is None:
        return "экземпляра исполнителя нет в реестре"
    if not is_self_pickup(task.project):
        return "проект не в самоподборе"
    if not await offers_repo.can_receive_offer(s, task, now, who.principal):
        return "карточка сейчас не выдаётся"
    if await pm_models.owner_assigned(s, task):
        return "карточку закрепил владелец"
    mark = await open_mark(s, task.room, task.task_id)
    if not room.admits(mark):
        return "нет места новому прогону"
    if mark is not None:
        if not await offers_repo.submitter_first(s, task.room, task.task_id, (ident.instance_id,)):
            return "прежний прогон первым доводит тот, кто его ставил"
    elif project_key_or_none(task.project) not in free:
        return "каталог проекта занят"
    elif (why := (await pickup_returns(s, task.room, task.task_id)).refusal(
            who.principal, now)) is not None:
        return why
    try:
        await _check_eligible(s, task, executor, who.principal, ident, now, access)
    except NotAllowed as exc:
        return _one_line(f"допуск не подтверждён: {exc}")
    if reason := await pm_models.refusal(s, task, now, who.principal, None, ident):
        return _one_line(f"PM: {reason}")
    if await fitness.withheld(s, task, ident.instance_id):
        return "PM держит карточку для более подходящего исполнителя"
    return None


async def _take(room: str, task_id: str, who: LeaseHolder, free: frozenset[str],
                access: ProjectAccess, batches: BatchQueue,
                admission: Admission, quota: Gate) -> PickedTask | str:
    """Взятая карточка или причина, почему её не взять."""
    async with get_session() as s:
        await take_turn(s)
        await batches.enter(s)
        ident = await resolve_instance(s, who.principal, who.instance)
        task = await s.scalar(select(RoomTaskRow).where(
            RoomTaskRow.room == room, RoomTaskRow.task_id == task_id,
        ).with_for_update(skip_locked=True))
        if ident is None:
            return "экземпляр исполнителя не найден"
        if task is None:
            return "карточку сейчас берёт другая сессия"
        if (why := await _unsuited(s, task, who, ident, free, access, admission)) is not None:
            return why
        if not await batches.allows(s, task):
            return "не черёд по пачкам или файлы карточки в работе"
        if not await quota.opens(s, (room, task_id)):
            return "нет запаса подписки"
        apply_claim(task, agent=who.principal, now=utc_naive_now(), lease_seconds=ACCEPT_LEASE_S,
                    session=None, account=None, identity=ident)
        await record_event(s, room=room, task_id=task_id, kind="claimed", agent=who.principal,
                           fencing_token=task.fencing_token,
                           data={"via": "next", "instance_id": ident.instance_id})
        picked = OfferedTask("", 0, room, task_id, task.project, task.title, task.note,
                             await whole_step(s, room, task_id, task.next_action))
        prior = await open_submission(s, picked)
        # повтор постановки с тем же ключом должен дать брокеру то же задание, что и первая
        author = prior.principal if prior is not None and prior.principal else who.principal
        rework = (await pickup_returns(s, room, task_id)).rework_brief(author)
        if rework is not None:
            picked = replace(picked, rework=rework)
        fencing = task.fencing_token
        await s.commit()
        return PickedTask(picked, fencing, prior)


async def _hand_to_coordinator(who: LeaseHolder, room: str, task_id: str) -> bool:
    """Предел доработок: одно сообщение координатору на карточку, исполнителя и счёт.
    False — сообщения нет, следующий такт попробует снова."""
    async with get_session() as s:
        past = await pickup_returns(s, room, task_id)
    times = past.reworks.get(who.principal, 0)
    last = past.handed.get(who.principal)
    return await post_alert(
        f"broker-reworks:{room}:{task_id}:{who.principal}:{times}", who.principal,
        f"Карточка {task_id} вернулась на доработку к {who.principal} уже {times}-й раз подряд. "
        f"Больше {REWORK_LIMIT} доработок подряд он сам не берёт, чтобы не ходить по кругу. "
        f"Последняя сдача: {last.line if last else 'ветка не записана'}. Решите, кто её "
        "доведёт: другой исполнитель, человек, или задачу нужно переписать.",
        room=room, task_id=task_id)


async def _explain(who: LeaseHolder, room: str, task_id: str, why: str) -> None:
    """Одна строка в журнале на смену причины, без уведомлений; предел доработок — координатору."""
    key = (who.principal, room, task_id)
    if _SAID.get(key) == why:
        return
    if len(_SAID) >= SAID_MAX:
        _SAID.clear()
    _SAID[key] = why
    log.info("%s не берёт карточку %s: %s", who.principal, task_id, why)
    if why == OVER_LIMIT and not await _hand_to_coordinator(who, room, task_id):
        _SAID.pop(key, None)


async def pick_task(who: LeaseHolder, free: frozenset[str], access: ProjectAccess, *,
                    room: str = "main", admission: Admission = UNGATED) -> PickedTask | None:
    """Первая по приоритету карточка, которую этот исполнитель вправе вести прямо сейчас.
    free — проекты, чей каталог у брокера свободен.
    admission — есть ли место новому прогону; без него берутся только карточки со своим прогоном."""
    async with get_session() as s:
        granted = await _granted(s, room, who.principal)
        waiting = await _candidates(s, room, granted, free) if granted else []

    async def queue() -> AsyncIterator[str]:
        for task_id in waiting:
            yield task_id

    batches = BatchQueue(room=room, agent=who.principal, instance_id=who.instance_id)
    quota = Gate(who.instance_id)

    async def ready(s: AsyncSession, task: RoomTaskRow) -> bool:
        return await offers_repo.can_receive_offer(s, task, utc_naive_now(), who.principal)

    async for task_id in batches.walk(queue(), ready):
        taken = await _take(room, task_id, who, free, access, batches, admission, quota)
        if isinstance(taken, PickedTask):
            _SAID.pop((who.principal, room, task_id), None)
            return taken
        await _explain(who, room, task_id, taken)
    return None
