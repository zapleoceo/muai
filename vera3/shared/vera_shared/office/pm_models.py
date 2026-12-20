"""PM recommendations constrain automatic routing, never establish permissions."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import or_, select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.intake_common import office_room

CLASSES = {"simple": ("terra", "haiku"), "standard": ("sonnet", "sol"), "complex": ("astra", "opus")}


def family(model: str) -> str | None:
    match = re.fullmatch(
        r"(?:(?:codex-sub/)?gpt-[0-9]+(?:[.][0-9]+)?-(terra|sol|astra)|"
        r"(?:claude-sub/)?claude-(haiku|sonnet|opus)-[0-9]+(?:[.-][0-9]+)?)"
        r"(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?", model.casefold())
    return (match[1] or match[2]) if match else None


async def profiles(db, now: datetime) -> dict[str, tuple[str, str, str]]:
    """Instance -> principal, session, declared model. Never guess from the session name."""
    latest = (select(Report.id).where(Report.executor_id == Instance.instance_id)
              .order_by(Report.at.desc(), Report.id.desc()).limit(1).correlate(Instance).scalar_subquery())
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
        model = info.get("executor_model") if now - timedelta(minutes=15) <= inst.last_seen_at <= now else None
        if reg and reg.epoch == inst.epoch and reg.principal == inst.principal:
            if reg.status in {"disabled", "offline", "sleeping", "quota"} or reg.quota_state == "exhausted":
                continue
            if at and now - timedelta(minutes=30) <= at <= now and isinstance(reg.model, dict):
                declared = reg.model.get("declared")
                if declared and (body or {}).get("model") == reg.model:
                    if model and declared != model:
                        continue
                    model = declared
        if isinstance(model, str) and family(model):
            found[inst.instance_id] = (inst.principal, session, model)
    return found


async def policy_for(db, task) -> dict | None:
    if getattr(task, "created_by", None) != "office_dashboard" or task.room != office_room() or not any(
            isinstance(ref, dict) and ref.get("ref") == "office_pm:" + task.task_id for ref in task.refs or []):
        return None
    item = await db.get(Item, ("office_pm", task.task_id))
    if not item or not item.body.get("models"):
        return None
    # Explicit manual assignment, recorded under the human credential, outranks automatic selection.
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.data["after"]["responsible"].as_string().is_not(None)
    ).order_by(Event.id.desc()).limit(1))
    if (last and last.source_kind == "human" and task.responsible == last.data["after"]["responsible"]
            and last.data.get("before", {}).get("responsible") != task.responsible):
        return {**item.body, "manual": task.responsible}
    return item.body


def waiting(models) -> str:
    return ("Нужен свободный исполнитель " + " или ".join(m.title() for m in models)
            + ". Укажите точную модель через room_executor_register или office_report и отметьтесь в Room. "
            "Подбор повторится автоматически.")


async def eligible(db, task, now, ranked):
    policy = await policy_for(db, task)
    if not policy:
        return ranked
    known = await profiles(db, now)
    if manual := policy.get("manual"):
        return tuple(i for i in ranked if i in known and known[i][1] == manual)
    return tuple(i for i in ranked if i in known and family(known[i][2]) in policy["models"])


async def refusal(db, task, now, agent, session, identity) -> str | None:
    policy = await policy_for(db, task)
    if not policy:
        return None
    known = await profiles(db, now)
    if manual := policy.get("manual"):
        if (identity and known.get(identity.instance_id, ())[:2] == (agent, manual)
                or identity is None and session == manual and any(
                    (p, s) == (agent, manual) for p, s, _ in known.values())):
            return None
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    choices = {model for ident, (principal, label, model) in known.items()
               if principal == agent and (identity is None or identity.instance_id == ident)
               and (session == label or identity is not None and not session)}
    if len(choices) == 1 and family(choices.pop()) in policy["models"]:
        return None
    return waiting(policy["models"])
