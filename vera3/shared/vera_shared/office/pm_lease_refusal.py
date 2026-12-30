"""Reject ineligible PM leases and describe their waiting reasons."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import (
    device_route,
    pm_access,
    pm_executor_profiles,
    pm_owner_choice,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import release_queue
from vera_shared.room.personal import is_personal, private_recipient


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
    if choices:
        return None
    if manual:
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    return "Подтвердите сессию через room_executor_register или office_report."
