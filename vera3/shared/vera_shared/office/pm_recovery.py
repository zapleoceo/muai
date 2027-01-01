"""Evidence-based PM recovery. Caller holds the task lock throughout."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import models_office_registry  # noqa: F401 — office_offers FK
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import block_retry, delivered, event_wait, pm_acceptance, pm_owner_choice
from vera_shared.office.areas import PERSONAL, area_of, load_rules
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.dispatch.offers_repo import advance_epoch, dispatch_row, withdraw_open
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.intake_common import auto_pickup
from vera_shared.redact_view import redact_view
from vera_shared.room.answer_requeue import PAUSE_PRIORITY
from vera_shared.room.attention import Attention
from vera_shared.room.ci_wait import CiVerdict
from vera_shared.room.claim_wait import claimed, wake_holder
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.release_wait import release_ref
from vera_shared.room.review_guard import review_condition
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice, clear_holder_wait
from vera_shared.room.transitions import (
    By,
    left_by,
    return_to_queue,
)
from vera_shared.room.wait_link import (
    awaited_cards,
    awaited_ci,
    awaited_finished,
    carried_events,
    claim_target,
)


def stopped(event: Any) -> Any:
    """SQL condition: a block with its reason. `task_finish(blocked)` writes it as a release, not as a block."""
    return or_(event.kind == "blocked", and_(
        event.kind == "released", event.data["status"].as_string() == "blocked", event.text != ""))


async def _dependency_block(db: AsyncSession, row: Task) -> bool:
    # A generic block may concern access, the build, or a decision. Require
    # an explicit dependency reference as well as confirmation in Room.
    if not row.depends_on:
        return False
    if row.waiting_decision_owner in row.depends_on:
        return True
    return await _blocked_by_dependency(db, [row]) == {row.task_id}


async def _blocked_by_dependency(db: AsyncSession, rows: list[Task]) -> set[str]:
    """Cards whose last block in this lease or carried by a pin cleanup names their own dependency."""
    if not rows:
        return set()
    lease = {row.task_id: row.fencing_token for row in rows}
    found = await db.execute(select(Event.task_id, Event.fencing_token, Event.text, Event.kind).where(
        Event.room == rows[0].room, Event.task_id.in_(lease), stopped(Event)).order_by(Event.id))
    carried = await carried_events(db, rows, "blocked")
    reason = {key: event.text for key, event in carried.items()}
    # A release with a report does not cancel the dependency that the block has named.
    reason.update({key: text for key, token, text, kind in found
                   if token == lease[key] and (kind == "blocked" or text.startswith("depends_on="))})
    return {row.task_id for row in rows
            if any(reason.get(row.task_id) == f"depends_on={key}" for key in row.depends_on or ())}


async def _scheduled_return(db, row, now: datetime):
    """An unattended developer timer must belong to this exact work cycle."""
    if row.lease_holder and (not row.lease_until or row.lease_until > now or _early(row, now)):
        return False
    if (row.status != "in_progress" or row.owner or row.pending_handoff_to
            or not row.holder_session or row.holder_session != row.responsible
            or row.waiting_decision_owner or not auto_pickup()
            or (row.project or "").casefold() not in {"office", "vera", "muai", "academy"}
            or await pm_owner_choice.owner_assigned(db, row) or await pm_owner_choice.policy_for(db, row)):
        return False
    events = select(Event).where(Event.room == row.room, Event.task_id == row.task_id)
    wait = await db.scalar(events.where(Event.kind == "waiting").order_by(Event.id.desc()).limit(1))
    seconds = (wait.data or {}).get("until_seconds") if wait else None
    if (not isinstance(seconds, int) or not 60 <= seconds <= 604800
            or wait.session != row.holder_session or wait.fencing_token != row.fencing_token
            or wait.text != row.waiting_reason
            or abs((row.waiting_until - wait.at).total_seconds() - seconds) > 5
            or (row.holder_seen_at is not None  # the holder came back after the wait
                and row.holder_seen_at > row.waiting_until - timedelta(seconds=seconds))):
        return False
    for event in await db.scalars(events):
        data = event.data or {}
        if (event.source_kind == "human" or data.get("auto_pickup") is False
                or (data.get("after") or {}).get("auto_pickup") is False
                or event.id > wait.id and event.kind in {"wait_resolved", "metadata_updated", "heartbeat"}):
            return False
    return True


def is_external(row: Task) -> bool:
    return area_of(row, load_rules()) != PERSONAL or any(
        isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ())


def _early(row: Task, now: datetime) -> bool:
    return bool(row.waiting_until and row.waiting_until > now)


def _held_back(row: Task, label: Attention, now: datetime, *, check_live: bool = False,
               control: bool = True) -> bool:
    states = {"lease_expired", "blocked", "unassigned"} | ({"waiting"} if _early(row, now) else set())
    return bool(label.owner_paused or label.state not in states or release_ref(row)
                or owner_wait(row)
                or _unconfirmed_voice(row.refs)
                or (not check_live and row.lease_holder and (not row.lease_until or row.lease_until > now))
                or (control and row.next_checkpoint_at and row.next_checkpoint_at > now and not row.waiting_until))


def _taken(room: Any, task_id: Any, now: datetime) -> Any:
    """Handed in for review, delivered by an attestation, or already offered."""
    return or_(review_condition(room, task_id), _reserved(room, task_id, now))


def _reserved(room: Any, task_id: Any, now: datetime) -> Any:
    return or_(
        exists().where(Event.room == room, Event.task_id == task_id, Event.kind == "delegated_attestation"),
        exists().where(Offer.room == room, Offer.task_id == task_id, Offer.state == "sent", Offer.expires_at > now))


async def _busy_elsewhere(db: AsyncSession, row: Task, now: datetime) -> bool:
    return not await _deps_done(db, row) or bool(await db.scalar(select(_taken(row.room, row.task_id, now))))


def _event_counts(row: Task, label: Attention) -> bool:
    """An event may end the wait before its time. A question is another wait."""
    return bool(not label.question_with and row.priority < PAUSE_PRIORITY and not is_external(row))


async def ready_for_event(db: AsyncSession, row: Task, label: Attention, now: datetime, *,
                          control: bool = True) -> bool:
    """Nothing but the awaited event keeps the card from the queue. control=False: the next check is no obstacle."""
    return (not _held_back(row, label, now, control=control) and _event_counts(row, label)
            and not await _busy_elsewhere(db, row, now))


async def _event_came(db: AsyncSession, row: Task, label: Attention, ci: CiVerdict | None) -> str | None:
    """Why the rest of the timer means nothing."""
    if not _event_counts(row, label):
        return None
    if ci:  # the wait may have been replaced while GitHub was answering
        return ci.text if await awaited_ci(db, row) == ci.awaited else None
    # Legacy capacity-only wait; a real CI link always wins.
    if (quota_only(row.waiting_reason) and not row.waiting_decision_owner and row.auto_pickup
            and not await awaited_ci(db, row) and not await unresolved(db, row.room, row.task_id)):
        return "Лимит исполнителя не блокирует задачу: возврат в общий пул"
    return "Карточка, которую ждали, закончена" if await awaited_finished(db, row) else None


def _may_return(row: Task, label: Attention, now: datetime) -> bool:
    """What `recover` needs from the card itself. The quota of a live holder is left for it to prove."""
    if _held_back(row, label, now, check_live=True):
        return False
    if _early(row, now):
        return _event_counts(row, label) and bool(
            event_wait.marked(row) or awaited_cards(row) or quota_only(row.waiting_reason) or claim_target(row.waiting_reason))
    if row.status == "blocked":
        return True
    return bool(row.waiting_until or (row.pending_handoff_to and row.lease_holder))


async def worth_locking(db: AsyncSession, rows: list[Task], labels: dict[tuple[str, str], Attention],
                        now: datetime) -> set[str]:
    """Cards of one room that `recover` may return: the number of queries does not grow with their number.

    Only drops cards that `recover` would refuse. It repeats every check under the lock."""
    rows = [row for row in rows if _may_return(row, labels[row.room, row.task_id], now)]
    if not rows:
        return set()
    room = rows[0].room
    if awaited := {key for row in rows for key in row.depends_on or ()}:
        done = set(await db.scalars(select(Task.task_id).where(
            Task.room == room, Task.task_id.in_(awaited), Task.status == "done")))
        rows = [row for row in rows if done.issuperset(row.depends_on or ())]
    if not rows:
        return set()
    # Only notifying the current holder is compatible with a pending review.
    wake = [row.task_id for row in rows if row.lease_holder and row.lease_until
            and row.lease_until > now and _early(row, now) and claim_target(row.waiting_reason)]
    review = review_condition(Task.room, Task.task_id)
    return set(await db.scalars(select(Task.task_id).where(
        Task.room == room, Task.task_id.in_([row.task_id for row in rows]),
        ~_reserved(Task.room, Task.task_id, now),
        or_(~review, Task.task_id.in_(wake)) if wake else ~review)))


async def _parked_for_quota(db: AsyncSession, row: Task, label: Attention, now: datetime) -> bool:
    """A legacy holder explicitly stopped work for its own quota, on this exact fence."""
    if (not _event_counts(row, label) or label.state != "waiting" or not row.auto_pickup
            or not row.lease_holder or not row.lease_until or row.lease_until <= now
            or row.pending_handoff_to or row.waiting_decision_owner or not quota_only(row.waiting_reason)
            or await pm_owner_choice.owner_assigned(db, row) or await awaited_ci(db, row)
            or await unresolved(db, row.room, row.task_id)):
        return False
    events = select(Event).where(Event.room == row.room, Event.task_id == row.task_id)
    wait = await db.scalar(events.where(Event.kind == "waiting").order_by(Event.id.desc()).limit(1))
    seconds = (wait.data or {}).get("until_seconds") if wait else None
    if (not wait or wait.source_kind == "human"
            or (wait.fencing_token, wait.agent, wait.session, wait.text) != (
                row.fencing_token, row.lease_holder, row.holder_session, row.waiting_reason)
            or not isinstance(seconds, int) or not 60 <= seconds <= 604800
            or abs((row.waiting_until - wait.at).total_seconds() - seconds) > 5
            or (row.holder_seen_at and row.holder_seen_at > wait.at + timedelta(seconds=5))
            or (row.last_progress_at and row.last_progress_at > wait.at + timedelta(seconds=5))):
        return False
    # Any later substantive event/renewal means we can no longer prove the worker
    # is parked; allow only watchdog observations, never a competing lease.
    return not bool(await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > wait.id,
        Event.kind != "watchdog_action").limit(1)))


async def _after_event(db: AsyncSession, row: Task, label: Attention, wait: Event, now: datetime) -> str | None:
    """Only a confirmed event returns the card. An expired check asks the responsible one again."""
    if not _event_counts(row, label) or await _busy_elsewhere(db, row, now):
        return None
    if not (message := await event_wait.news(db, row, wait)):
        return None if _early(row, now) else await event_wait.check(db, row, wait, now)
    reason = (f"Событие подтвердил {message.from_agent}, сообщение {message.id}: "
              f"{redact_view(message.body)[:event_wait.GIST]}")
    await withdraw_open(db, row.room, row.task_id, now, "pm_requeue")
    verify = await delivered.only_rest(db, row, reason, now=now)
    clear_holder_wait(row)
    return_to_queue(row, by=By.PM, now=now)
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action", agent="watchdog",
                       source_kind=SERVICE, text=reason, fencing_token=row.fencing_token, data={
                           "action": "pm_requeue", "auto_pickup": row.auto_pickup, "from": label.state,
                           "block": "event", "message_id": message.id, **verify})
    return reason


async def recover(db: AsyncSession, row: Task, label: Attention, now: datetime, *,
                  disconnected: bool = False, ci: CiVerdict | None = None) -> str | None:
    """Only resolve a proven blocker. A return to the pool never grants a lease."""
    milestone = _early(row, now) and bool(claim_target(row.waiting_reason))
    parked = False if milestone else await _parked_for_quota(db, row, label, now)
    # A progress reminder cannot extend the lease of a confirmed disconnected holder.
    lost = disconnected and label.state == "lease_expired"
    if _held_back(row, label, now, check_live=parked or milestone, control=not lost):
        return None
    if wait := await event_wait.current(db, row):
        return await _after_event(db, row, label, wait, now)
    if milestone:
        if ci or row.status != "in_progress" or not _event_counts(row, label):
            return None
        wait = await claimed(db, row, now)
        if not wait:
            return None
        if row.lease_holder and (not row.lease_until or row.lease_until > now):
            if (not row.lease_until or not await _deps_done(db, row)
                    or await db.scalar(select(_reserved(row.room, row.task_id, now)))):
                return None
            return await wake_holder(db, row, now, wait.id)
        early = "Связанную карточку взяли в работу"
    else:
        early = await _event_came(db, row, label, ci) if _early(row, now) else None
    if _early(row, now) and not early:
        return None
    expired = bool(row.waiting_until and row.waiting_until <= now)
    if row.status == "blocked":
        # A manual technical check has a review time, not an automatic restart time.
        if (expired and not row.auto_pickup and not row.lease_holder and row.waiting_reason
                and not row.depends_on and not row.waiting_decision_owner
                and await db.scalar(select(Event.id).where(
                    Event.room == row.room, Event.task_id == row.task_id,
                    Event.fencing_token == row.fencing_token, Event.kind == "released",
                    Event.data["manual_wait"].as_boolean().is_(True)).limit(1))):
            return None
        reason = ("Все указанные зависимости выполнены" if row.depends_on
                  else "PM вернул блокировку без решения владельца в общую очередь")
    elif early:
        reason = early
    elif row.pending_handoff_to and row.lease_holder:
        reason = "Срок аренды отправителя истёк до подтверждения передачи"
    elif lost:
        reason = "Исполнитель не на связи, срок аренды истёк. Повторный подбор PM"
    elif expired:
        reason = "Истёк срок ожидания исполнителя"
    else:
        return None
    if await _busy_elsewhere(db, row, now):
        return None
    if row.status == "blocked" and not await block_retry.ready(db, row, now):
        return None
    previous = row.lease_holder
    if parked:
        row.fencing_token += 1  # the earlier parked worker cannot resume this lease
    if (expired or early) and not row.auto_pickup and await _scheduled_return(db, row, now):
        row.auto_pickup = True
        reason += ". Возврат в автоматический подбор после наблюдения"
    await withdraw_open(db, row.room, row.task_id, now, "pm_requeue")
    verify = await delivered.only_rest(db, row, now=now, check_before_pickup=True)
    if previous and not parked and (row.lease_until is None or row.lease_until <= now):
        await record_event(db, room=row.room, task_id=row.task_id, kind="lease_expired",
                           agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                           text=reason, data={"holder": previous, "freed": True, **left_by(row)})
    if (expired and not early and not parked and not verify and _event_counts(row, label)
            and not quota_only(row.waiting_reason) and not await awaited_ci(db, row)
            and not await pm_owner_choice.owner_assigned(db, row)
            and (review := await pm_acceptance.defer(db, row, now))):
        return review
    clear_holder_wait(row)
    return_to_queue(row, by=By.PM, now=now)
    # Direct claims leave no accepted offer to restart the old dispatch window.
    # A fresh epoch only invites selection; the live pass still checks admission.
    if (lost and row.auto_pickup and is_canary(row.project) and not verify
            and _event_counts(row, label) and not await pm_owner_choice.owner_assigned(db, row)):
        advance_epoch(await dispatch_row(db, row.room, row.task_id), now)
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent="watchdog", source_kind=SERVICE, text=reason,
                       fencing_token=row.fencing_token, data={
                           "action": "pm_requeue", "previous_holder": previous,
                           "auto_pickup": row.auto_pickup, "from": label.state, **verify,
                           **({"parked_quota": True} if parked else {}),
                           **({"ci": {**asdict(ci.awaited), "outcome": ci.outcome,
                                      "conclusion": ci.conclusion}} if ci and early else {})})
    return reason
