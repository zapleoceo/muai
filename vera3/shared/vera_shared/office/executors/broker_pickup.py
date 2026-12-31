"""Самоподбор серверного исполнителя: та же очередь, что у room_task_next, без офера.

Свободный исполнитель сам берёт следующую подходящую карточку проектов OFFICE_SELF_PICKUP. Под
блокировкой строки действуют те же проверки, что и в office_accept: допуск и доказанный доступ к
проекту, готовность, ёмкость, устройство, личный контур. Вторая сессия ту же строку не получит.
Карточку с незакрытым прогоном берёт тот, кто его ставил: прогон доводится, а не ставится заново.
Что лежит в очереди и почему карточка не подошла, знает broker_queue.py."""
from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import delivered, fitness, pm_lease_refusal, pm_owner_choice
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.accept import ACCEPT_LEASE_S, _check_eligible
from vera_shared.office.executors.broker_answers import run_answers
from vera_shared.office.executors.broker_marks import CLAIMED_MODEL, open_mark
from vera_shared.office.executors.broker_model import AstraUnavailable, ModelsBusy
from vera_shared.office.executors.broker_model_gate import ModelGate
from vera_shared.office.executors.broker_open_prs import agents_pull
from vera_shared.office.executors.broker_queue import (
    candidates,
    explain,
    forget,
    one_line,
    withheld,
)
from vera_shared.office.executors.broker_repo import OfferedTask, Submission, open_submission
from vera_shared.office.executors.broker_reservations import UNGATED, Admission, take_turn
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.executors.broker_run_state import LeaseHolder
from vera_shared.office.full_brief import whole_step
from vera_shared.office.pm_estimates import take_estimate
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import registry_repo
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key, access_key_or_none
from vera_shared.office.self_pickup import is_self_pickup, self_pickup_projects
from vera_shared.room.comments import comment_texts
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.personal import private_project
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import apply_claim
from vera_shared.room.task_view import brief_apart
from vera_shared.timeutil import utc_naive_now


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
            found.add(access_key(key))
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
        return project in {access_key_or_none(p) for p in verified}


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
    past = await pickup_returns(s, task.room, task.task_id)
    if (why := await withheld(s, task, now, who.principal, past)) is not None:
        return why
    if await pm_owner_choice.owner_assigned(s, task):
        return "карточку закрепил владелец"
    mark = await open_mark(s, task.room, task.task_id)
    if not room.admits(mark):
        return "нет места новому прогону"
    if mark is not None:
        if not await offers_repo.submitter_first(s, task.room, task.task_id, (ident.instance_id,)):
            return "прежний прогон первым доводит тот, кто его ставил"
        if (why := past.resting(who.principal, now)) is not None:
            return why
    elif access_key_or_none(task.project) not in free:
        return "каталог проекта занят"
    elif (why := past.refusal(who.principal, now)) is not None:
        return why
    try:
        await _check_eligible(s, task, executor, who.principal, ident, now, access,
                              running=mark is not None)
    except NotAllowed as exc:
        return one_line(f"допуск не подтверждён: {exc}")
    if reason := await pm_lease_refusal.refusal(s, task, now, who.principal, None, ident):
        return one_line(f"PM: {reason}")
    if await fitness.withheld(s, task, ident.instance_id):
        return "PM держит карточку для более подходящего исполнителя"
    return None


async def _take(room: str, task_id: str, who: LeaseHolder, free: frozenset[str],
                access: ProjectAccess, batches: BatchQueue,
                admission: Admission, gate: ModelGate | None = None) -> PickedTask | str:
    """Взятая карточка или причина, почему её не взять."""
    async with get_session() as s:
        await take_turn(s, always=gate is not None)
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
        try:
            model = await gate.reserve(s, task) if gate is not None else None
        except (ModelsBusy, AstraUnavailable) as exc:
            return one_line(f"модель: {exc}")
        now = utc_naive_now()
        verify = await delivered.before_pickup(s, task, now)
        apply_claim(task, agent=who.principal, now=now, lease_seconds=ACCEPT_LEASE_S,
                    session=None, account=None, identity=ident)
        estimated = await take_estimate(s, task)  # the run then reports what is left of it
        await record_event(s, room=room, task_id=task_id, kind="claimed", agent=who.principal,
                           fencing_token=task.fencing_token,
                           data={"via": "next", "instance_id": ident.instance_id, **verify, **estimated,
                                 **({CLAIMED_MODEL: model} if model else {})})
        picked = OfferedTask("", 0, room, task_id, task.project, task.title, task.note,
                             await whole_step(s, room, task_id, task.next_action), steps=tuple(task.steps or ()))
        prior = await open_submission(s, picked)
        picked = replace(picked, rework=(await pickup_returns(s, room, task_id)).rework_brief(),
                         answers=await run_answers(s, task), brief=brief_apart(task),
                         comments=await comment_texts(s, task))
        fencing = task.fencing_token
        await s.commit()
        return PickedTask(picked, fencing, prior)


async def pick_task(who: LeaseHolder, free: frozenset[str], access: ProjectAccess, *,
                    room: str = "main", admission: Admission = UNGATED,
                    gate: ModelGate | None = None) -> PickedTask | None:
    """Первая по приоритету карточка, которую этот исполнитель вправе вести прямо сейчас.
    free — проекты, чей каталог у брокера свободен.
    admission — есть ли место новому прогону; без него берутся только карточки со своим прогоном.
    gate — пределы моделей: карточка без свободной модели остаётся в очереди."""
    async with get_session() as s:
        granted = await _granted(s, room, who.principal)
        waiting = await candidates(s, who.principal, room, granted, free) if granted else {}

    async def queue() -> AsyncIterator[str]:
        for task_id, personal in waiting.items():
            if (why := await agents_pull(room, task_id)) is None:
                yield task_id
            elif not personal:
                await explain(who.principal, room, task_id, why)

    batches = BatchQueue(room=room, agent=who.principal, instance_id=who.instance_id)

    async def ready(s: AsyncSession, task: RoomTaskRow) -> bool:
        past = await pickup_returns(s, task.room, task.task_id)
        return await withheld(s, task, utc_naive_now(), who.principal, past) is None

    async for task_id in batches.walk(queue(), ready):
        taken = await _take(room, task_id, who, free, access, batches, admission, gate)
        if isinstance(taken, PickedTask):
            forget(who.principal, room, task_id)
            return taken
        if not waiting[task_id]:  # номер личной карточки в журнал не пишется
            await explain(who.principal, room, task_id, taken)
    return None
