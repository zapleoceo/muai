"""Resolve registered PM executors and enforce project access at claim time."""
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
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.office.routing.project_key import project_key_or_none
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
        if pm_presence.detached(info, inst.epoch, seen):
            continue
        if current:
            if (reg.status in {"disabled", "offline", "sleeping", "quota"}
                    or reg.quota_state == "exhausted"):
                continue
            if at and now - timedelta(minutes=30) <= at <= now and isinstance(reg.model, dict):
                declared = reg.model.get("declared")
                if declared and (body or {}).get("model") == reg.model:
                    model = declared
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


def waiting() -> str:
    return "Нужен свободный зарегистрированный исполнитель. Подбор повторится автоматически."


async def _allowed(db, task, policy, instance_id, now, *, bound):
    if not policy.get("access_required"):
        return True
    project = policy.get("project")
    if (not isinstance(project, str)
            or project_key_or_none(task.project) != project_key_or_none(project)):
        return False
    return await pm_access.can_execute(db, project, instance_id, now, trusted=True,
                                       workspace_id=policy.get("workspace_id"), bound=bound)


def private_project(project: str | None) -> bool:
    return project_key_or_none(project) in {"personal", "family"}


def private_recipient(principal: str, session: str | None, *, configured: bool) -> bool:
    """A grant may authorize a dedicated principal, never the shared developer account."""
    if not principal or principal.casefold() == "dot":
        return False
    if principal == "codex":
        return session == "DOT"
    return principal == "claude-duet" or configured


async def eligible(db, task, now, ranked):
    from vera_shared.office import common_pool

    if await device_route.requested_machine(db, task):
        return ()
    ranked = await common_pool.screen(db, task, ranked, now)
    policy = await policy_for(db, task)
    private = private_project(task.project)
    if not policy and not private:
        return ranked
    configured = private and await pm_access.configured(db, task.project)
    known = await profiles(db, now)
    manual = (policy or {}).get("manual")
    result = []
    for ident in ranked:
        if ident not in known:
            continue
        principal, label, _ = known[ident]
        if private and not private_recipient(principal, label, configured=configured):
            continue
        if configured and not await pm_access.can_execute(db, task.project, ident, now, trusted=True):
            continue
        if (not manual or label == manual) and (not policy or await _allowed(
                db, task, policy, ident, now, bound=True)):
            result.append(ident)
    return tuple(result)


async def refusal(db, task, now, agent, session, identity, *, chosen: bool = False) -> str | None:
    # Recheck the pool at the lease boundary, whether the worker used next,
    # an explicit claim, handoff or an offer. A session name is not a grant.
    from vera_shared.office import common_pool

    # chosen: the owner handed the card over, which is an assignment.
    ident = identity.instance_id if identity else None
    if not chosen and await common_pool.device_refuses(db, task, agent, session, ident, now):
        return "common_pool_closed: " + common_pool.DEVICE
    if not await common_pool.permits(db, task, agent, session, ident, now, chosen=chosen):
        if await common_pool.message_closed(db, task):
            return "common_pool_closed: " + common_pool.INCOMING
        return ("common_pool_closed: карточка больше не открыта для общего пула. "
                "Нужен исполнитель проекта, допуск или назначение владельца.")
    project = task.project or ""
    private = private_project(project)
    # A private card taken off automatic pickup is still private. Only the owner's assignment opens it.
    pinned = private and not task.auto_pickup and not chosen and not task.task_id.startswith("help-")
    if task.room == office_room() and project and (
            pinned and not await owner_assigned(db, task)
            or task.auto_pickup and (private or task.responsible in DISPATCHERS
                                     or task.task_id.startswith("vera-inbox-"))):
        configured = await pm_access.configured(db, project)
        if private:
            label = session
            if agent == "codex":
                binding = await db.get(Instance, identity.instance_id) if identity else None
                label = ((binding.client_info or {}).get("session") if binding and binding.principal == agent
                         and binding.epoch == identity.epoch and session in (None, "DOT") else None)
            if not private_recipient(agent, label, configured=configured):
                return "Личный контур: нужен Дуэт, DOT или отдельный исполнитель с допуском."
        if configured and (not identity or not await pm_access.can_execute(
                db, project, identity.instance_id, now, trusted=True)):
            return "project_access_required: нужен действующий доступ к проекту."
    if machine := await device_route.requested_machine(db, task):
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
        if not task.responsible:
            return None
        body = Item.body
        delivery = await db.scalar(select(body).where(
            Item.kind == "inbox_delivery", body["room"].as_string() == task.room,
            body["task"].as_string() == task.task_id, body["state"].as_string() == "sent",
            body["target"].as_string() == task.responsible, body["verify_access"].as_boolean().is_(True),
        ).order_by(body["sent_at"].as_string().desc()).limit(1))
        if not delivery:
            return None
        policy = {"access_required": True, "project": task.project, "manual": task.responsible}
        if (delivery["recipient"] != agent or identity is None
                or not await pm_access.configured(db, task.project)):
            return "Назначение ожидает подтверждения сессией с действующим допуском к проекту."
    known = await profiles(db, now)
    manual = policy.get("manual")
    choices = [ident for ident, (principal, label, _) in known.items()
               if principal == agent and (identity is None or identity.instance_id == ident)
               and (session == label or (identity is not None and not session))
               and (not manual or label == manual)]
    if manual and not choices:
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    if not choices:
        return "Подтвердите сессию через room_executor_register или office_report."
    # A matching session label establishes registration. Workspace access is checked separately.
    for ident in choices:
        if await _allowed(db, task, policy, ident, now, bound=identity is not None):
            return None
    return ("project_access_required: нет действующего допуска проекта "
            "или подтверждения рабочего места. Проверьте доступ текущего экземпляра. "
            "Задача остаётся закреплена за держателем либо остаётся доступна для подбора.")
