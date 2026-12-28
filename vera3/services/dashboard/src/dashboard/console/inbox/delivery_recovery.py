"""Re-arm a returned task under its original 087 key. Never re-run input classification."""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import history_scope, jobs, live_dispatcher
from vera_shared.inbox.delivery import delivery, delivery_safety, pickup_backoff
from vera_shared.inbox.wake import FAILED
from vera_shared.office import pm_owner_choice
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import auto_pickup, office_room
from vera_shared.office.self_pickup import in_self_pickup, is_self_pickup
from vera_shared.office.task_intake import MANUAL
from vera_shared.room.owner_block import (
    clear_all_wait,
    owner_continue_event,
    owner_wait,
)
from vera_shared.room.review_guard import review_condition
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.inbox import delivery_retry
from dashboard.console.studio_team import repo

PAGE = 16
log = logging.getLogger(__name__)
RETURNED = ("accepted", "protected", "reassigned")
PM_WAITING = ("waiting_model", "waiting_executor")


async def _repair_owner_wait(db, task):
    """Replay the missing wait resolution only for a verified older owner Continue."""
    if not owner_wait(task) or not task.auto_pickup or task.status != "open" or task.lease_holder:
        return
    events = (await db.scalars(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id,
        owner_continue_event() | Event.kind.in_(("waiting", "wait_resolved"))
    ).order_by(Event.id.desc()).limit(2))).all()
    if len(events) != 2:
        return
    continued, wait = events
    if (continued.kind != "unblocked" or continued.data.get("auto_pickup") is not True
            or wait.kind != "waiting" or (wait.data or {}).get("decision_owner") != "owner"
            or task.waiting_until is None or task.waiting_until > continued.at):
        return
    clear_all_wait(task)
    await record_event(db, room=task.room, task_id=task.task_id, kind="wait_resolved",
                       agent="office_dashboard", source_kind="service", fencing_token=task.fencing_token,
                       data={"source": "owner_continue", "owner_event_id": continued.id, "wait_event_id": wait.id})


async def _issued(db: AsyncSession, job: Item, task: Task) -> bool:
    """Trigger 087 creates a ticket for every new card. Only a request or an acceptance proves that
    the card was issued live, so that re-arming it does not replay history."""
    body = job.body
    if (body.get("room"), body.get("task")) != (task.room, task.task_id):
        return False
    if body.get("issued") or body.get("sent_at") or body.get("accepted_at"):
        return True
    return bool(await db.scalar(select(Message.id).where(
        Message.room == task.room, Message.task_id == task.task_id, Message.from_agent == "office_dashboard",
        Message.status == "request", Message.message_id.startswith("inbox-issue-")).limit(1)))


async def _opened_live(db: AsyncSession, task: Task) -> bool:
    """A card opened after the live intake began is not history, even when its first request never went out.

    Without the boundary the two cannot be told apart, so the card stays where it is."""
    since = (await repo.get_body(db, "inbox", "recovery", lock=False) or {}).get("since")
    return bool(since and task.created_at and jobs.stamp(task.created_at) >= since)


async def _dispatch(db, job, task, now, *, pm_retry=False):
    # Same ticket and task locks as D1. No second issue or artificial claim.
    await db.flush()
    offer = await delivery._advance(db, job, task, now, server_dispatcher=True)
    state = job.body["state"]
    due = now + (pickup_backoff.RETRY if job.body.get(pickup_backoff.EXHAUSTED) else timedelta(minutes=15))
    if pm_retry and state in (*PM_WAITING, "sent"):
        # Keep a bounded audit trail even when the same reason produces no new card event.
        count = job.body.get("pm_recheck", {}).get("count", 0)
        job.body = {**job.body, "pm_recheck": {"count": count + 1, "at": jobs.stamp(now), "result": state}}
        due = now + timedelta(minutes=1)
    if state == "sent" and (closes := pickup_backoff.closes_at(job.body)):
        due = closes
    if offer:
        jobs.finish(job, state, due=now)  # let the normal worker run post-commit offer recovery
    text = ("Подбор выполнен. Ожидается подтверждение приёма." if state == "sent" else
            job.body.get("reason") or "Проверен маршрут выдачи задачи.")
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "watchdog_action"
    ).order_by(Event.id.desc()).limit(1))
    if state != "sent" and last and last.text == text and (last.data or {}).get("delivery") == state:
        return True  # The card already shows this result. The worker keeps looking for an executor.
    await record_event(
        db, room=task.room, task_id=task.task_id, kind="watchdog_action", agent="watchdog",
        source_kind="service", fencing_token=task.fencing_token, text=text,
        data={"action": "pm_followup", "state": "unassigned", "dispatcher": "Server_Dispatcher",
              "delivery": state, "responsible": task.responsible, "due": due.isoformat()})
    return True


async def _resume(room: str, task_id: str, event_id: int, *, nudge=False, dispatch=False,
                  manual=False, pm_retry=False) -> bool:
    async with get_session() as db:
        cfg = await repo.get_body(db, "inbox", "config", lock=False)
        if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
            return False
        # Same lock order as deliver(). A concurrent recovery of a missing 087 row must
        # re-read the key after obtaining the task lock, before it can insert.
        key = (jobs.DELIVERY, str(event_id))
        job = await db.get(Item, key, with_for_update={"skip_locked": True} if pm_retry else True)
        task = await db.get(Task, (room, task_id), with_for_update={"skip_locked": True})
        if not task or is_self_pickup(task.project) or area_of(task, load_rules()) != PERSONAL:
            return False
        now = utc_naive_now()
        if dispatch and (not task.auto_pickup or task.waiting_until or task.waiting_reason
                         or any(isinstance(r, dict) and r.get("kind") == "jira" for r in task.refs or ())
                         or (await live_dispatcher.read_state(db))["owner_paused"]):
            return False
        legacy_default = (auto_pickup() and not task.auto_pickup and task.waiting_reason == MANUAL
                          and task.owner is None and task.responsible in DISPATCHERS
                          and any(ref.get("kind") == "source" and str(ref.get("ref")).startswith("office:")
                                  for ref in task.refs or [] if isinstance(ref, dict)))
        if not (task.auto_pickup or legacy_default) or await pm_owner_choice.owner_assigned(db, task):
            return False
        if not job:
            job = await db.get(Item, key)
            if pm_retry and job:
                return False  # locked by a worker or inserted after our first read
        if pm_retry:
            policy = await pm_owner_choice.policy_for(db, task)
            if not pm_owner_choice.awaits_pick(task, policy) or policy.get("state") != "ready":
                return False
            initial = "room_event_id" in policy and (not job or job.body.get("state") == "queued")
            if not initial and (not job or job.body.get("state") not in PM_WAITING):
                return False
            if job:
                closes = pickup_backoff.closes_at(job.body)
                if job.body.get("fence") or (closes and closes > now):
                    return False
        issued = bool(job and await _issued(db, job, task))
        # The request names only the card. No text and no fact of a protected project leaves with it.
        live = issued or await _opened_live(db, task)
        if not live and history_scope.protected_facts({"project": task.project}):
            return False
        refs = {str(ref.get("ref")) for ref in task.refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}
        if task_id.startswith("vera-inbox-"):
            refs.add(task_id.removeprefix("vera-inbox-"))
        if refs:
            ids = [int(ref) for ref in refs if ref.isdecimal() and len(ref) < 20 and int(ref) < 2**63]
            if len(ids) != len(refs) or not live and await history_scope.excluded(db, ids):
                return False
        if job:
            body = job.body
            if dispatch and body.get("state") in {"sent", "queued", "waiting_model", "waiting_executor"}:
                if (body.get("fence") or (body.get("room"), body.get("task")) != (room, task_id)
                        or (body.get("state") == "sent" and ((closes := pickup_backoff.closes_at(body)) is None
                            or closes > now))
                        or not await delivery_safety._safe(db, task)):
                    return False
                return await _dispatch(db, job, task, now, pm_retry=pm_retry)
            if (nudge and (body.get("room"), body.get("task")) == (room, task_id)
                    and body.get("state") in {"waiting_executor", "waiting_model"} and not body.get("fence")
                    and task.auto_pickup and await delivery_safety._safe(db, task)):
                jobs.finish(job, body["state"], due=utc_naive_now())
                return True
            back = body.get("state") in RETURNED or (
                manual and body.get("state") == FAILED or await delivery_retry.renewed(db, job, task))
            if (not back or body.get("due") or body.get("fence")
                    or (body.get("room"), body.get("task")) != (room, task_id)):
                return False
        await _repair_owner_wait(db, task)
        if not await delivery_safety._safe(db, task, known_intake_wait=legacy_default):
            return False
        if legacy_default:
            task.auto_pickup, task.waiting_reason = True, None
            await record_event(db, room=room, task_id=task.task_id, kind="metadata_updated",
                               agent="office_dashboard", source_kind="service",
                               data={"source": "intake_default", "auto_pickup": True})
        if not job:
            job = Item(kind=key[0], id=key[1], body={})
            db.add(job)
        # Attempts n, n+1 and n+2 belong to the old delivery. Reusing a message ID
        # would silently deduplicate the new pickup against the previous executor.
        # An accepted card starts a new series. After a pause the unanswered one continues.
        kept = {"issued": True} if issued else {}
        if job.body.get("state") != "accepted" and pickup_backoff.MISSES in job.body:
            kept[pickup_backoff.MISSES] = job.body[pickup_backoff.MISSES]
        job.body = {**kept, "id": key[1], "room": room, "task": task_id, "at": jobs.stamp(task.created_at),
                    "attempt": job.body.get("attempt", 0) + 3}
        jobs.finish(job, "queued", due=utc_naive_now())
        if dispatch:
            return await _dispatch(db, job, task, now, pm_retry=pm_retry)
        return True


async def recheck_delivery(room: str, task_id: str, *, dispatch=False, manual=False) -> bool:
    """Revisit one overdue PM ticket after releasing the task lock, preserving the job fence."""
    async with get_session() as db:
        ident = await db.scalar(select(func.min(Event.id)).where(
            Event.room == room, Event.task_id == task_id, Event.kind == "created"))
    return bool(ident and await _resume(room, task_id, ident, nudge=True, dispatch=dispatch, manual=manual))


async def recover_deliveries(after: str = "") -> str:
    """Bounded keyset sweep. A protected first page must not starve later tasks."""
    room = office_room()
    created = select(func.min(Event.id)).where(
        Event.room == Task.room, Event.task_id == Task.task_id, Event.kind == "created",
    ).correlate(Task).scalar_subquery()
    eligible = Task.auto_pickup.is_(True)
    if auto_pickup():
        eligible = or_(eligible, and_(Task.auto_pickup.is_(False), Task.waiting_reason == MANUAL,
                                     Task.owner.is_(None), Task.responsible.in_(DISPATCHERS)))
    async with get_session() as db:
        rows = (await db.execute(
            select(Task.task_id, created).outerjoin(
                Item, (Item.kind == jobs.DELIVERY) & (Item.id == cast(created, String))
            ).where(Task.room == room, Task.task_id > after, Task.status == "open",
                    ~in_self_pickup(Task.project),
                    eligible, Task.lease_holder.is_(None),
                    or_(Task.waiting_until.is_(None), Task.waiting_until <= utc_naive_now()),
                    Task.pending_handoff_to.is_(None),
                    Task.recovery_hold.is_(False), ~review_condition(), created.is_not(None),
                    or_(Item.id.is_(None), Item.body["state"].as_string().in_((*RETURNED, FAILED))))
            .order_by(Task.task_id).limit(PAGE)
        )).all()
    for task_id, ident in rows:
        try:
            await _resume(room, task_id, ident)
        except Exception as exc:
            # Each attempt owns a separate transaction. Revisit failures after wraparound.
            log.warning("Office delivery recovery deferred event=%s error=%s", ident, type(exc).__name__)
    return rows[-1][0] if len(rows) == PAGE else ""
