"""A server listens on office_wait. Bind an unanswered PM brief only with its addressed offer."""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import live_dispatcher
from vera_shared.inbox.delivery import delivery_hold, delivery_pm, selection
from vera_shared.office import (
    common_pool,
    fitness,
    pm_access,
    pm_executor_profiles,
    pm_executor_selection,
    pm_model_fit,
    pm_owner_choice,
    pm_reach,
)
from vera_shared.office.agent_names import model_title
from vera_shared.office.dispatch import accept, live, offers_repo, retry_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.executors.broker_config import HOST_NAME
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.timeutil import utc_naive_now


async def offer_waiting(
    db: AsyncSession, task: Task, epoch: int | None, ranked: tuple[str, ...]
) -> bool:
    """Called under task lock after Router. The caller rolls back on a failed offer."""
    if (
        task.responsible != pm_owner_choice.PM_WAITING_ASSIGNEE
        or not is_canary(task.project)
        or task.owner
        or (await live_dispatcher.read_state(db))["owner_paused"]
    ):
        return False
    pm = await db.get(
        Item, ("office_pm", task.task_id), with_for_update=True, populate_existing=True
    )
    policy = await pm_owner_choice.policy_for(db, task)
    if (
        not pm
        or not policy
        or not pm_owner_choice.awaits_pick(task, policy)
        or policy.get("state") != "ready"
        or policy.get("executor_instance")
        or policy.get("executor_principal")
        or policy.get("responsible") != task.responsible
    ):
        return False
    now = utc_naive_now()
    models = policy.get("models") or ()
    # A Room listener may have become available while Router was running.
    if await selection.pm_routes(
        db,
        now,
        task.project,
        policy["title"] + " " + policy["goal"],
        skip_task=task.task_id,
        common_pool=bool(await delivery_hold.shared(db, task)),
        needs=await fitness.card_needs(db, task),
        models=models,
    ):
        return False
    epochs: dict[str, int] = {}
    profiles = await pm_executor_profiles.profiles(db, now, unknown=True, epochs=epochs)
    reach = await pm_reach.look(
        db, task.room, now, task.project, profiles, task_id=task.task_id, private=False, pool=False
    )
    ranked, _ = await retry_repo.split_busy(db, task.project, ranked)
    await hold_policy(db, exclusive=False)
    for ident in await pm_executor_selection.eligible(db, task, now, ranked):
        if ident not in profiles:
            continue
        principal, label, model = profiles[ident]
        if not pm_access.is_server(principal) or ident not in reach.registrations:
            continue
        reg, free = await offers_repo.lock_pm_slot(db, ident)
        if not reg or free <= 0:
            continue
        reserved = await selection.reserved_slots(db, task.room, utc_naive_now(), task.task_id)
        # The server supplies its display name at hello, before the first model report.
        declared = (reg.model or {}).get("declared")
        if (
            ident not in reach.bearers
            or ident in reach.declined
            or len(label) > 128
            or reserved[label.casefold()] >= free
            or not (re.fullmatch(r"[\w.-]+", label)
                    or (isinstance(declared, str)
                        and label == f"{model_title(declared)} · {HOST_NAME}"))
            or label in common_pool.DIRECTORY
            or label in pm_owner_choice.PENDING_ASSIGNEES
        ):
            continue
        binding = await pm_owner_choice.executor_binding(db, ident, epochs[ident], principal)
        if not binding:
            continue
        now = utc_naive_now()
        try:
            await accept._check_eligible(
                db,
                task,
                reg,
                principal,
                LeaseIdentity(ident, epochs[ident]),
                now,
                PgProjectAccess(task.room),
            )
        except NotAllowed:
            continue
        verdict = await pm_model_fit.judge(db, ident, model, models, (task.room, task.task_id))
        if not verdict.ok:
            continue
        route = selection._Route(principal, model, quota=verdict.quota, fit=verdict.fit)
        why = selection.route_reason(route) if models else None
        before = task.responsible, task.updated_at, pm.body
        task.responsible, task.updated_at = label, now
        pm.body = {
            **pm.body,
            **binding,
            "responsible": label,
            "executor_principal": principal,
            "executor_model": model,
            "executor_reason": why,
        }
        await db.flush()
        if not await live.reopen_offer(db, task, now, previous_epoch=epoch, ranked=(ident,)):
            task.responsible, task.updated_at, pm.body = before
            await db.flush()
            continue
        await delivery_pm._complete_pm_issue(db, task, pm, route, why)
        return True
    return False
