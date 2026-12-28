"""Request a factual release check without offering the task or reusing a verdict."""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import selection
from vera_shared.office import device_route, fitness, pm_owner_choice, pm_presence
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_estimates import has_pm_ref
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room import qa, qa_independence, qa_release
from vera_shared.room.personal import is_personal
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.task_lease import _unconfirmed_voice


class Review(NamedTuple):
    name: str
    principal: str
    instance: str
    epoch: int
    revision: int
    instruction: str


async def backup(db: AsyncSession, row: Task, now: datetime, prior: dict) -> Review | None:
    """The project listener can report evidence. Only the regular QA path can accept it."""
    if (row.status != "open" or not row.auto_pickup or row.owner or row.recovery_hold
            or row.waiting_reason or row.waiting_until or row.waiting_decision_owner or row.pending_handoff_to
            or (row.lease_holder and row.lease_until and row.lease_until > now)
            or is_personal(row) or _unconfirmed_voice(row.refs) or not qa.system_repo(row.project)
            or not await _deps_done(db, row) or await pm_owner_choice.owner_assigned(db, row)
            or await device_route.requested_machine(db, row)):
        return None
    event = await qa.latest(db, row)
    data = event.data or {} if event else {}
    if (not event or event.kind != "qa_passed" or event.at != prior.get("stage_at")
            or data.get("project") != row.project or data.get("repo") != qa.system_repo(row.project)
            or type(data.get("pr")) is not int or data["pr"] <= 0
            or not qa.SHA.fullmatch(str(data.get("sha") or ""))):
        return None
    policy = await pm_owner_choice.policy_for(db, row)
    if policy is None:
        # Direct Room orders can predate PM intake. A missing or invalid linked policy
        # is never equivalent to a direct order. This path grants no task access.
        if (row.room != office_room() or row.created_by in ("intake", "office_dashboard")
                or row.responsible not in pm_owner_choice.PENDING_ASSIGNEES
                or has_pm_ref(row.task_id, row.refs or ())
                or await db.get(Item, ("office_pm", row.task_id)) is not None):
            return None
    elif policy.get("manual") or "access_required" not in policy:
        return None
    routes = await selection.pm_routes(db, now, row.project, row.title or "", skip_task=row.task_id,
                                       needs=await fitness.card_needs(db, row), models=(policy or {}).get("models") or ())
    if prior.get("release_review") and prior.get("qa_revision") == event.id:
        routes = {name: route for name, route in routes.items()
                  if route.instance_id != prior.get("reviewer_instance")}
    if not routes:
        return None
    authors = (await qa_independence.authors_of(db, [row]))[row.task_id]
    for name in sorted(routes, key=lambda n: n == prior.get("reviewer")):
        route = routes[name]
        if not route.instance_id or route.epoch is None:
            continue
        instance = await db.get(Instance, route.instance_id)
        if (not instance or instance.principal != route.principal or instance.epoch != route.epoch
                or not pm_presence.listening_at(instance.client_info or {}, instance.epoch, row.room, now)
                or await qa_independence.may_review(db, row, (route.principal, route.instance_id), authors)):
            continue
        check = "Сверь CI, фактическую выкладку и оставшийся шаг."
        snap = await db.get(Snapshot, (data["repo"], data["pr"]))
        facts = snap.facts or {} if snap else {}
        if await qa_release._back_for_rework(db, row, event):
            check = "После ОТК карточку вернули. Раздели результат прошлого выпуска и новое поручение."
        elif facts.get("sha") == data["sha"] and facts.get("state") == "merged":
            check = "Сверь дерево выпуска, факт выкладки и критерии приёмки."
        instruction = (f"Только сверка {data['repo']} #{data['pr']} ({data['sha'][:8]}). {check} "
                       "Ответь в этой ветке фактами, препятствием и сроком следующего действия. "
                       "Не бери аренду, не меняй карточку, не запускай разработку, приёмку или выпуск.")
        return Review(name, route.principal, route.instance_id, route.epoch, event.id, instruction)
    return None
