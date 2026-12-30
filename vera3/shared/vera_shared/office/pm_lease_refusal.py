"""Reject ineligible PM leases and describe their waiting reasons."""
from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import (
    device_route,
    pm_access,
    pm_executor_profiles,
    pm_executor_selection,
    pm_model_fit,
    pm_owner_choice,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import release_queue
from vera_shared.room.personal import is_personal, private_recipient

# A session that suits the brief less waits this long for a better free one, then takes the card.
FALLBACK_AFTER = timedelta(minutes=30)


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.utcoffset() is not None else at


def waited(since: datetime | None, now: datetime) -> bool:
    """The card has waited long enough for its family: a weaker session with access may take it."""
    return since is not None and _naive(now) - _naive(since) >= FALLBACK_AFTER


async def _requested(db: Any, labels: Collection[str], skip: tuple[str, str]) -> dict[str, int]:
    """Cards that wait for a session to take them: they hold its slot as a lease does."""
    if not labels:
        return {}
    names = [label.casefold() for label in labels]
    rows = await db.execute(select(func.lower(Task.responsible), func.count()).where(
        Task.room == skip[0], Task.task_id != skip[1], Task.status == "open",
        Task.lease_holder.is_(None), func.lower(Task.responsible).in_(names)
    ).group_by(func.lower(Task.responsible)))
    return {label: int(count) for label, count in rows}


async def _better_free(db: Any, known: dict[str, tuple[str, str, str | None]], ident: str,
                       rank: tuple[int, int, int], models: Collection[str], task: Any,
                       now: datetime) -> bool:
    """Another free session that would get this card suits the brief better, so this one leaves
    the card to it.

    Free: its leases and the cards it was asked to take leave a slot of its registration.
    Would get it: `pm_reach`, the rule of `selection.pm_routes`, then `admitted`, and with the
    batches on a proven room of a server executor, without which the queue gives it nothing."""
    from vera_shared.office import batch_quota, common_pool, pm_reach
    from vera_shared.office.registry import registry_repo

    card = (task.room, task.task_id)
    others = [one for one in known if one != ident]
    if not others:
        return False
    leases = await registry_repo.live_leases(db, others, now)
    asked = await _requested(db, [known[one][1] for one in others], card)
    free = []
    for one in others:
        reg = await db.get(Reg, one)
        slots = reg.max_parallel if reg else 1
        if leases.get(one, 0) + asked.get(known[one][1].casefold(), 0) < slots:
            free.append(one)
    if not free:
        return False
    # A personal card is never judged, so it does not come here.
    reach = await pm_reach.look(db, task.room, now, task.project, known, task_id=task.task_id, private=False,
                                pool=bool(common_pool.evidence(task.project, task.task_id, False)))
    fixed = pm_reach.watchers(task.project, f"{task.title or ''} {task.next_action or ''}")
    reachable = [one for one in free if await reach.way(db, one, fixed=fixed)]
    for one in await pm_executor_selection.admitted(db, task, reachable, now):
        verdict = await pm_model_fit.judge(db, one, known[one][2], models, card)
        if verdict.ok and verdict.rank < rank and await batch_quota.Gate(one).opens(db, card):
            return True
    return False


def waiting(private: bool = False) -> str:
    need = ("Личные и семейные карточки берут только Дуэт и DOT. Нужна их свободная сессия, которая слушает Room."
            if private else "Нужен свободный зарегистрированный исполнитель.")
    return f"{need} Подбор повторится автоматически."


async def private_refusal(db, task, agent, session, identity) -> str | None:
    """Who may hold a personal card, or be told about it."""
    if not is_personal(task) or task.room != office_room():
        return None
    # The account is shared, so the session name comes from the verified instance, not from the request.
    inst = await db.get(Instance, identity.instance_id) if identity else None
    label = ((inst.client_info or {}).get("session") if inst and inst.principal == agent
             and inst.epoch == identity.epoch and session in (None, (inst.client_info or {}).get("session")) else None)
    if private_recipient(agent, label):
        return None
    return "Личный контур: такие карточки берут только Дуэт и DOT."


async def refusal(db, task, now, agent, session, identity, *, chosen: bool = False,
                  explicit: bool = False) -> str | None:
    # The lease boundary, whether the worker used next, an explicit claim, handoff or an offer.
    from vera_shared.office import common_pool

    # chosen: the owner handed the card over, which is an assignment. explicit: a claim by task_id.
    # A session that names the card takes it: the choice of PM is a hint, not a lock (decision of the owner, 29.12).
    named = explicit and not pm_access.is_server(agent)
    ident = identity.instance_id if identity else None
    if ident:
        reg = await db.get(Reg, ident, populate_existing=True)
        if (reg and reg.epoch == identity.epoch and reg.principal == agent
                and reg.paused_until and reg.paused_until > now):
            return "Этот экземпляр исполнителя на паузе; карточка доступна другим."
    if not chosen and await common_pool.device_refuses(db, task, agent, session, ident, now, explicit=explicit):
        return "common_pool_closed: " + common_pool.DEVICE
    if task.room == office_room() and await pm_access.server_barred(db, task.project, agent, ident, now):
        return "project_access_required: серверный исполнитель работает только в проектах, которые ему настроены."
    if private := await private_refusal(db, task, agent, session, identity):
        return private
    machine = await device_route.requested_machine(db, task)
    if machine and is_self_pickup(task.project):
        # Nobody hands the card out, so there is no binding. The registered computer decides.
        inst = await db.get(Instance, ident) if ident else None
        own = (inst.client_info or {}).get("session") if inst else None
        if not own or not await device_route.machine_access(
                db, task, machine, ident, identity.epoch, own, now):
            return "Нужна сессия на названном устройстве с подтверждённым доступом к проекту."
    elif machine:
        binding = await device_route.current_binding(db, task)
        if (not identity or not binding or binding["device_route"] != machine
                or binding.get("instance") != identity.instance_id
                or binding.get("epoch") != identity.epoch
                or binding.get("recipient") != agent
                or not session or session != task.responsible
                or session != binding.get("responsible")
                or binding.get("fence") != task.fencing_token
                or not binding.get("until") or now >= datetime.fromisoformat(binding["until"])
                or not await device_route.machine_access(
                    db, task, machine, identity.instance_id, identity.epoch, session, now)):
            return "Нужен назначенный исполнитель и действующий доступ к устройству."
    if explicit and release_queue.queued(task) and release_queue.who(task) == agent:
        return None  # the release was handed to this agent; the brief still names the developer
    policy = await pm_owner_choice.policy_for(db, task)
    if not policy:
        return None
    if not chosen and not named and pm_owner_choice.awaits_pick(task, policy):
        return pm_owner_choice.PM_WAITING_PICK
    private = is_personal(task)
    known = await pm_executor_profiles.profiles(db, now, unknown=True)
    manual = policy.get("manual")
    if manual and policy.get("room_event_id") and not task.auto_pickup and pm_access.is_server(agent):
        return "Карточка адресована конкретной локальной сессии."
    if not chosen and not named and (target := pm_owner_choice.selected_target(task, policy)):
        profile = known.get(ident) if identity else None
        bound = policy.get("executor_instance")
        if (not profile or profile[:2] != target or agent != target[0]
                or bound and (ident != bound or identity.epoch != policy.get("executor_epoch"))):
            return "PM выдал карточку другому экземпляру. Дождитесь повторного подбора."
    choices = [ident for ident, (principal, label, _) in known.items()
               if principal == agent and (identity is None or identity.instance_id == ident)
               and (session == label or (identity is not None and not session))
               and (not manual or label == manual)]
    models = () if manual or private or named else policy.get("models") or ()
    if choices and models:
        # A self-pickup follows the order of every other hand-out. A session
        # that suits the brief less leaves the card to a better free one, FALLBACK_AFTER at most.
        card, deferred = (task.room, task.task_id), False
        for ident in choices:
            verdict = await pm_model_fit.judge(db, ident, known[ident][2], models, card)
            if not verdict.ok:
                continue
            # The session the card was handed to keeps it: it was chosen by the same order.
            handed = known[ident][1] == task.responsible
            if (verdict.claim_rank == pm_model_fit.BEST or handed or waited(task.created_at, now)
                    or not await _better_free(db, known, ident, verdict.claim_rank, models, task, now)):
                return None
            deferred = True
        if not deferred:
            return "pm_requirements: " + pm_model_fit.lacking([pm_model_fit.QUOTA_LOW], models) + "."
        minutes = FALLBACK_AFTER.total_seconds() / 60
        return ("pm_requirements: свободна сессия, которая лучше подходит по ТЗ. "
                f"Карточка ждёт её не дольше {minutes:.0f} минут с создания.")
    if choices:
        return None
    if manual:
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    return "Подтвердите сессию через room_executor_register или office_report."
