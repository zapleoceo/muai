"""Delivery to Room is durable. Only a live, matching lease confirms receipt."""

from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import jobs, selection
from dashboard.console.inbox.policy import Row

ACK = timedelta(seconds=120)
CHECK = timedelta(seconds=3)
PRINCIPALS = {name: "dot" for name in selection.PROFILES | {selection.PM, "Acer_Dispatcher"}}
PRINCIPALS.update({"DOT": "codex", "dot": "dot", "PM_Astra_Cloud": "pm_astra_cloud"})


async def issue(db: AsyncSession, task: Task, attempt: int, *, reserve: bool = False) -> None:
    target = selection.PM if reserve else task.responsible
    if not target or target not in PRINCIPALS:
        raise ValueError("unknown delivery route")
    digest = sha256(task.task_id.encode()).hexdigest()
    await add_message(
        db,
        room=task.room,
        message_id=f"inbox-issue-{digest}-{attempt}",
        task_id=task.task_id,
        from_agent="office_dashboard",
        to_agent=PRINCIPALS[target],
        status="request",
        body=(
            f"{target}, проверьте отсутствие приёма и назначение в карточке."
            if reserve
            else f"{target}, подтвердите приём захватом карточки."
        ),
    )


async def _safe(db: AsyncSession, task: Task) -> bool:
    if (
        task.status != "open"
        or task.lease_holder
        or task.pending_handoff_to
        or task.waiting_reason
        or task.waiting_until
        or task.waiting_decision_owner
        or task.recovery_hold
        or _unconfirmed_voice(task.refs)
        or await attestation_for(db, task.room, task.task_id)
    ):
        return False
    if await db.scalar(
        select(Question.qid)
        .where(
            Question.room == task.room,
            Question.task_id == task.task_id,
            Question.status.in_(("open", "answered")),
        )
        .limit(1)
    ):
        return False
    deps = set(task.depends_on)
    if deps:
        done = await db.scalars(
            select(Task.task_id).where(
                Task.room == task.room, Task.task_id.in_(deps), Task.status == "done"
            )
        )
        return set(done) == deps
    return True


async def _accepted(db: AsyncSession, task: Task, now: datetime) -> Row | None:
    if not task.lease_holder or not task.lease_until or task.lease_until <= now:
        return None
    event = await db.scalar(
        select(Event)
        .where(
            Event.room == task.room,
            Event.task_id == task.task_id,
            Event.kind == "offer_accepted",
            Event.fencing_token == task.fencing_token,
        )
        .limit(1)
    )
    if event:
        data = event.data or {}
        offer = await db.get(Offer, data.get("offer_id")) if data.get("offer_id") else None
        if (
            offer
            and offer.room == task.room
            and offer.task_id == task.task_id
            and offer.executor_id == task.holder_instance
            and offer.state == "accepted"
            and offer.offer_epoch == data.get("offer_epoch")
            and offer.accepted_fencing == task.fencing_token
        ):
            return {
                "via": "office_accept",
                "offer_id": offer.offer_id,
                "offer_epoch": offer.offer_epoch,
            }
        return None
    target = task.responsible
    if target and (task.holder_session or task.lease_holder) == target:
        principal = PRINCIPALS.get(target, target)
        if task.lease_holder == principal or (target == "DOT" and task.lease_holder == "dot"):
            return {"via": "lease"}
    return None


async def _advance(db: AsyncSession, item: Item, task: Task, now: datetime) -> None:
    details = item.body
    origin = datetime.fromisoformat(details["at"])
    if proof := await _accepted(db, task, now):
        jobs.finish(
            item,
            "accepted",
            accepted_at=jobs.stamp(now),
            accepted_ms=jobs.elapsed(origin, now),
            **proof,
        )
        return
    if not await _safe(db, task):
        jobs.finish(item, "protected")
        return
    if await db.scalar(
        select(Offer.offer_id)
        .where(
            Offer.room == task.room,
            Offer.task_id == task.task_id,
            Offer.state == "sent",
            Offer.expires_at > now,
        )
        .limit(1)
    ):
        jobs.finish(item, "offered", due=now + CHECK)
        return
    if not task.responsible:
        if not task.auto_pickup:
            jobs.finish(item, "manual")
            return
        task.responsible = selection.PM
    if details.get("target") and task.responsible != details["target"]:
        jobs.finish(item, "reassigned")
        return
    if details.get("escalated_at"):
        # Continue observing the real lease without repeating the escalation.
        jobs.finish(item, details["state"], due=now + timedelta(seconds=30))
        return
    if task.responsible not in PRINCIPALS:
        # No guessing an account from a label. Alert the known coordinator once.
        await issue(db, task, 2, reserve=True)
        jobs.finish(
            item, "unroutable", due=now + timedelta(seconds=30), escalated_at=jobs.stamp(now)
        )
        return
    if "sent_at" not in details:
        deadline = now + ACK
        if not task.next_checkpoint_at or task.next_checkpoint_at > deadline:
            task.next_checkpoint_at = deadline
        prior = await db.scalar(
            select(Message.id)
            .where(
                Message.room == task.room,
                Message.task_id == task.task_id,
                Message.status == "request",
                Message.to_agent == PRINCIPALS[task.responsible],
            )
            .limit(1)
        )
        if not prior:
            await issue(db, task, 0)
        await record_event(
            db,
            room=task.room,
            task_id=task.task_id,
            kind="metadata_updated",
            agent="office_dashboard",
            source_kind="service",
            data={
                "responsible": task.responsible,
                "next_checkpoint_at": task.next_checkpoint_at.isoformat(),
            },
        )
        jobs.finish(
            item,
            "sent",
            target=task.responsible,
            due=now + CHECK,
            sent_at=jobs.stamp(now),
            delivery_ms=jobs.elapsed(origin, now),
            deadline=jobs.stamp(deadline),
        )
        return
    deadline = datetime.fromisoformat(details["deadline"])
    if now < deadline:
        jobs.finish(item, details["state"], due=min(deadline, now + CHECK))
    elif not details.get("reminded"):
        await issue(db, task, 1)
        jobs.finish(
            item, "reminded", due=now + CHECK, reminded=True, deadline=jobs.stamp(now + ACK)
        )
    else:
        await issue(db, task, 2, reserve=True)
        jobs.finish(
            item, "escalated", due=now + timedelta(seconds=30), escalated_at=jobs.stamp(now)
        )


async def deliver(ticket: Row) -> None:
    async with get_session() as db:
        item = await jobs.held(db, jobs.DELIVERY, ticket)
        if not item:
            return
        task = await db.get(Task, (ticket["room"], ticket["task"]), with_for_update=True)
        if not task or task.room != office_room() or area_of(task, load_rules()) != "personal":
            jobs.finish(item, "excluded")
            return
        await _advance(db, item, task, utc_naive_now())
