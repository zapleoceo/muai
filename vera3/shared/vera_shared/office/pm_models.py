"""Resolve registered PM executors and keep private work with Duet and DOT."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import or_, select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import device_route, pm_access, pm_presence
from vera_shared.office.agent_names import stated_model
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.task_fields import ASSIGNED

CLASSES = {
    "simple": ("terra", "haiku"),
    "standard": ("sonnet", "sol"),
    "complex": ("astra", "opus"),
}


def family(model: str) -> str | None:
    match = re.fullmatch(
        r"(?:(?:codex-sub/)?gpt-[0-9]+(?:[.][0-9]+)?-(terra|sol|astra)|"
        r"(?:claude-sub/)?claude-(haiku|sonnet|opus)-[0-9]+(?:[.-][0-9]+)?)"
        r"(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?", model.casefold())
    return (match[1] or match[2]) if match else None


async def profiles(db, now: datetime) -> dict[str, tuple[str, str, str]]:
    """Instance -> principal, session, declared model. Never guess from the session name."""
    latest = (select(Report.id).where(Report.executor_id == Instance.instance_id)
              .order_by(Report.at.desc(), Report.id.desc())
              .limit(1).correlate(Instance).scalar_subquery())
    query = (select(Instance, Reg, Report.at, Report.body)
             .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
             .outerjoin(Report, Report.id == latest)
             .where(or_(Instance.last_seen_at.between(now - timedelta(minutes=15), now),
                        Report.at.between(now - timedelta(minutes=30), now)))
             .execution_options(populate_existing=True))
    found = {}
    for inst, reg, at, body in await db.execute(query):
        info = inst.client_info or {}
        session = info.get("session") or inst.label
        if not isinstance(session, str) or not session:
            continue
        registered_recently = now - timedelta(minutes=15) <= inst.last_seen_at <= now
        model = info.get("executor_model") if registered_recently else None
        current = reg and reg.epoch == inst.epoch and reg.principal == inst.principal
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        if pm_presence.detached(info, inst.epoch, seen, now):
            continue
        if current:
            if (reg.status in {"disabled", "offline", "sleeping", "quota"}
                    or reg.quota_state == "exhausted" or (reg.paused_until and reg.paused_until > now)):
                continue
            if at and now - timedelta(minutes=30) <= at <= now and isinstance(reg.model, dict):
                declared = reg.model.get("declared")
                if declared and (body or {}).get("model") == reg.model:
                    model = stated_model(declared, model)
        if isinstance(model, str) and model:
            found[inst.instance_id] = (inst.principal, session, model)
    return found


async def policy_for(db, task) -> dict | None:
    if getattr(task, "created_by", None) != "office_dashboard" or task.room != office_room():
        return None
    item = await db.get(Item, ("office_pm", task.task_id))
    if not item or not item.body.get("models"):
        return None
    # New PM cards are linked by the server key. Editing task refs cannot drop access checks.
    if "access_required" not in item.body and not any(
            isinstance(ref, dict) and ref.get("ref") == "office_pm:" + task.task_id
            for ref in task.refs or []):
        return None
    if await owner_assigned(db, task):
        return {**item.body, "manual": task.responsible}
    return item.body


async def owner_assigned(db, task) -> bool:
    """Identify a human assignment without using the coordinator label as authorization."""
    if not task.responsible:
        return False
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.data["after"]["responsible"].as_string().is_not(None)
    ).order_by(Event.id.desc()).limit(1))
    if (last and last.source_kind == "human"
            and task.responsible == last.data["after"]["responsible"]
            and last.data.get("before", {}).get("responsible") != task.responsible):
        return True
    if task.waiting_reason == ASSIGNED:
        return True
    initial = await db.scalar(select(Event.data["assigned_to"].as_string()).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "created"
    ).order_by(Event.id).limit(1))
    return initial == task.responsible


async def owner_chose_other(db, task, instance_id: str) -> bool:
    """The owner has named the executor, and this session does not belong to it."""
    if task.responsible in DISPATCHERS or not await owner_assigned(db, task):
        return False
    inst = await db.get(Instance, instance_id)
    return not inst or task.responsible not in (
        (inst.client_info or {}).get("session") or inst.label, inst.principal)


def waiting(private: bool = False) -> str:
    if private:
        return "Личные и семейные карточки берут только Дуэт и DOT. Нужна их свободная сессия, которая слушает Room."
    return "Нужен свободный зарегистрированный исполнитель. Подбор повторится автоматически."


async def eligible(db, task, now, ranked):
    from vera_shared.office import common_pool, fitness

    if await device_route.requested_machine(db, task):
        return ()
    ranked = await common_pool.screen(db, task, ranked, now)
    ranked = tuple([ident for ident in ranked if not (
        await owner_chose_other(db, task, ident) or await fitness.withheld(db, task, ident))])
    policy = await policy_for(db, task)
    private = is_personal(task)
    if not policy and not private:
        return ranked
    known = await profiles(db, now)
    manual = (policy or {}).get("manual")
    result = []
    for ident in ranked:
        if ident not in known:
            continue
        principal, label, _ = known[ident]
        if private and not private_recipient(principal, label):
            continue
        if not manual or label == manual:
            result.append(ident)
    return tuple(result)


async def private_refusal(db, task, agent, session, identity) -> str | None:
    """Who may hold a personal card, or be told about it."""
    if not is_personal(task) or task.room != office_room():
        return None
    # The account is shared, so the session name comes from the verified instance, not from the request.
    inst = await db.get(Instance, identity.instance_id) if identity else None
    label = ((inst.client_info or {}).get("session") if inst and inst.principal == agent
             and inst.epoch == identity.epoch and session in (None, "DOT") else None)
    if private_recipient(agent, label):
        return None
    return "Личный контур: такие карточки берут только Дуэт и DOT."


async def refusal(db, task, now, agent, session, identity, *, chosen: bool = False,
                  explicit: bool = False) -> str | None:
    # The lease boundary, whether the worker used next, an explicit claim, handoff or an offer.
    from vera_shared.office import common_pool

    # chosen: the owner handed the card over, which is an assignment. explicit: a claim by task_id.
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
    policy = await policy_for(db, task)
    if not policy:
        return None
    known = await profiles(db, now)
    manual = policy.get("manual")
    choices = [ident for ident, (principal, label, _) in known.items()
               if principal == agent and (identity is None or identity.instance_id == ident)
               and (session == label or (identity is not None and not session))
               and (not manual or label == manual)]
    if choices:
        return None
    if manual:
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    return "Подтвердите сессию через room_executor_register или office_report."
