"""Delivery of a card with a PM access policy. Presence is rechecked under the task lock."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from functools import partial

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import jobs
from vera_shared.inbox.contracts import RECEIPT
from vera_shared.inbox.delivery import (
    delivery_hold,
    delivery_issue,
    pickup_backoff,
    pool_limits,
    selection,
)
from vera_shared.office import common_pool, fitness, pm_lease_refusal, pm_owner_choice
from vera_shared.office.dispatch import offers_repo, retry_repo
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatcher_names import DISPATCHERS, SERVER_DISPATCHER
from vera_shared.office.pm_owner_choice import CHOOSING, ISSUED, PM_WAITING_ASSIGNEE, UNPREPARED
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event


async def _deliver_pm(db, item, task, now, policy):
    """Recheck presence under the task lock before every new delivery."""
    details = before = item.body
    if policy.get("manual") and (chosen := await pickup_backoff.assigned_at(db, task)):
        details = pickup_backoff.forget(details, task.responsible, chosen)
    renewed = "deadline" in item.body and "deadline" not in details
    busy: set[str] = set()
    lacking: Counter = Counter()
    pool = None if policy.get("manual") else await delivery_hold.shared(db, task)
    needs = await fitness.card_needs(db, task)
    find = partial(
        selection.pm_routes, db, now, task.project, policy["title"] + " " + policy["goal"],
        skip_task=task.task_id, manual=policy.get("manual"), common_pool=bool(pool), busy=busy,
        account=policy.get("executor_principal"), needs=needs, models=policy.get("models") or ())

    async def routes_now(**kwargs):
        lacking.clear()  # the reason tells about the last search only
        return await find(lacking=lacking, **kwargs)

    routes = await routes_now()
    target = task.responsible
    deadline = datetime.fromisoformat(details["deadline"]) if details.get("deadline") else None
    closes = pickup_backoff.closes_at(details)
    missed = {
        label: datetime.fromisoformat(at)
        for label, at in details.get("unanswered_at", {}).items()
    }
    for label in details.get("unanswered", ()):
        missed.setdefault(label, deadline or datetime.fromisoformat(details["at"]))
    current = routes.get(target)
    unchanged = (current and not renewed and policy.get("responsible") == target
                 and current.principal == policy.get("executor_principal"))
    automatic = task.auto_pickup and not policy.get("manual")
    waiting_assignee = (SERVER_DISPATCHER if is_personal(task) or policy.get("stage") == UNPREPARED
                        else PM_WAITING_ASSIGNEE)
    scoped = automatic and waiting_assignee == PM_WAITING_ASSIGNEE
    has_executor = target and target not in DISPATCHERS and target != PM_WAITING_ASSIGNEE
    if (deadline and closes and now >= deadline and has_executor
            and (unchanged and details["state"] != "waiting_model"
                 or automatic and target == details.get("target"))):
        missed[target] = min(now, closes)
        if not await pickup_backoff.unread_until(db, task.room, details, now):
            await pool_limits.missed(db, task, details, missed[target])
    # A live session can miss one delivery while it is busy. Let new activity
    # after the missed deadline re-enable it once its growing cooldown has elapsed.
    backoff = await pickup_backoff.assess(db, task, details, missed, now, manual=not automatic)
    if backoff.avoid:
        routes = await routes_now(avoid=backoff.avoid)
        current = routes.get(target)
        unchanged = bool(unchanged and current and current.principal == policy.get("executor_principal"))
        missed.pop("DOT", None)
    if unchanged and scoped:
        binding = await pm_owner_choice.executor_binding(db, current.instance_id, current.epoch, current.principal)
        unchanged = binding is not None and all(policy.get(key) == value for key, value in binding.items())
    exhausted = pickup_backoff.unavailable(backoff, busy)
    details = item.body = {**details, pickup_backoff.MISSES: backoff.misses}
    missed = {
        label: at for label, at in (missed | backoff.blocked).items()
        if label in backoff.blocked or label not in routes or not routes[label].seen_at
        or routes[label].seen_at <= at
    }
    expired = set(missed)
    retry_context = {"unanswered": sorted(expired),
                     "unanswered_at": {label: jobs.stamp(at) for label, at in missed.items()}}
    if unchanged and target not in expired and details["state"] != "waiting_model":
        if not deadline:
            attempt = details.get("attempt", 0)
            if attempt:
                await delivery_issue.issue(db, task, attempt, recipient=current.principal)
            await delivery_issue._record_sent(db, item, task, now, attempt, recipient=current.principal,
                                              pool=pool if current.pooled else None)
        else:
            jobs.finish(item, "sent", due=min(deadline, now + delivery_issue.CHECK))
        return False
    replacement, binding = None, {}
    for label, route in routes.items():
        if label in expired:
            continue
        current_binding = await pm_owner_choice.executor_binding(
            db, route.instance_id, route.epoch, route.principal) if scoped else {}
        if current_binding is not None:
            replacement, binding = label, current_binding
            break
    if not replacement:
        recipient = details.get("recipient")
        if (automatic and details["state"] == "sent" and has_executor
                and target == details.get("target") and deadline and now < deadline
                and recipient and recipient == policy.get("executor_principal")
                and not await delivery_hold._withdrawn(db, task, details)):
            # A brief loss of presence must not discard the outstanding pickup request.
            jobs.finish(item, "sent", due=min(deadline, now + delivery_issue.CHECK))
            return False
        if (deadline and now >= deadline and recipient and recipient == policy.get("executor_principal")
                and await delivery_hold._hold(db, item, task, now, before)):
            return False
        reason = (pm_lease_refusal.waiting(is_personal(task)) if not policy.get("manual")
                  else "Назначенный владельцем исполнитель пока недоступен.")
        if not policy.get("manual") and policy.get("models"):
            reason = selection.waiting_for(policy["models"], lacking) + " " + reason
        if exhausted:
            reason = pickup_backoff.reason(exhausted)
        if not policy.get("manual") and await common_pool.card_closed(db, task):
            reason += " " + common_pool.DEVICE
        if not policy.get("manual") and needs:
            reason += f" {needs}"
        if automatic:
            if target != waiting_assignee:
                task.responsible, task.updated_at = waiting_assignee, now
                if deadline and task.next_checkpoint_at in (deadline, closes):
                    task.next_checkpoint_at = None
                pm = await db.get(Item, ("office_pm", task.task_id))
                pm.body = {**pm.body, "responsible": waiting_assignee,
                           "executor_principal": None, "executor_model": None,
                           "executor_instance": None, "executor_epoch": None}
            if target != waiting_assignee or exhausted and details.get("reason") != reason:
                await record_event(
                    db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                    agent="office_dashboard", source_kind="service", text=reason,
                    data={"responsible": waiting_assignee, "delivery": "waiting_model"},
                )
            pending = {k: v for k, v in details.items()
                       if k not in {"deadline", "sent_at", "recipient", "pool", pickup_backoff.WAIT}}
            item.body = await pickup_backoff.settle(
                db, task, {**pending, "target": waiting_assignee}, exhausted)
        jobs.finish(item, "waiting_model", reason=reason, **retry_context,
                    due=now + timedelta(seconds=15))
        if not automatic or not is_canary(task.project):
            return False
        return task.responsible != PM_WAITING_ASSIGNEE or (
            not routes and not exhausted and pm_owner_choice.awaits_pick(task, policy)
            and await retry_repo.has_free_broker(db, task.project, now))
    route = routes[replacement]
    await offers_repo.withdraw_open(db, task.room, task.task_id, now, "reassigned")
    attempt = details.get("attempt", 0) + 3
    task.responsible = replacement
    task.updated_at = now
    task.next_checkpoint_at = now + delivery_issue.ACK
    pm = await db.get(Item, ("office_pm", task.task_id), with_for_update=True, populate_existing=True)
    why = selection.route_reason(route) if policy.get("models") else None
    pm.body = {**pm.body, "responsible": replacement, "executor_principal": route.principal,
               "executor_model": route.model, "executor_reason": why, **binding}
    await delivery_issue.issue(db, task, attempt, recipient=route.principal)
    item.body = {k: v for k, v in details.items() if k != "reason"} | retry_context
    await delivery_issue._record_sent(db, item, task, now, attempt, recipient=route.principal,
                                      pool=pool if route.pooled else None)
    await _complete_pm_issue(db, task, pm, route, why)
    return False


async def _complete_pm_issue(db, task, pm, route, why: str | None) -> None:
    """A waiting brief is issued once, in the same locked transaction as its first delivery."""
    if pm.body.get("models") and route.below and pm.body.get("trusted", True) and not pm.body.get("qa_required"):
        # Release reads the QA event, including on reassignment of an already issued brief.
        pm.body = {**pm.body, "qa_required": True}
        await record_event(db, room=task.room, task_id=task.task_id, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", **{k: pm.body.get(k) for k in (
                               "complexity", "models", "qa_required", "decision_reason", "executor_model")}})
    if pm.body.get("state") != "ready" or pm.body.get("stage") != CHOOSING:
        return
    waiting = pm.body.get("reason")
    pm.body = {**pm.body, "stage": ISSUED,
               "reason": ISSUED + (" · " + why if why else "")}
    label = "Прямое поручение" if pm.body.get("trusted") else "Просьба из входящих"
    for source in sorted(set(pm.body.get("sources", ()))):
        receipt = await db.get(Item, (RECEIPT, source), with_for_update=True, populate_existing=True)
        if (receipt and receipt.body.get("task_id") == task.task_id
                and receipt.body.get("reason") == waiting):
            receipt.body = {**receipt.body, "pm_preparing": False, "reason": f"{label} · ТЗ готово"}
    if why:
        await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated",
                           agent="office_dashboard", source_kind="service", text=why,
                           data={"executor_model": route.model, "models": pm.body["models"], "quota": route.quota,
                                 "reserve": route.reserve, "below": route.below})
