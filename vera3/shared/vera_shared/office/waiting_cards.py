"""Open Office cards that nobody has taken for too long, with the reason known to the delivery worker."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, exists, func, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import device_route
from vera_shared.office.batch_claims import untouched_fences
from vera_shared.office.batch_quota import nobody_has_room
from vera_shared.office.batches import URGENT, batch_mode
from vera_shared.office.dispatch import quota_waits
from vera_shared.office.executors.broker_return_record import RETURNED
from vera_shared.office.files_in_work import files_free_since, files_wait
from vera_shared.office.name_book import shown_name
from vera_shared.office.self_pickup import in_self_pickup, is_self_pickup
from vera_shared.room.claim_gate import answered_questions, broker_run_refusal, check_new_lease
from vera_shared.room.owner_block import OWNER_LABELS, snooze_until
from vera_shared.room.personal import is_personal
from vera_shared.room.question_view import answered_instead
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.queue_filters import _no_live_lease
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.voice_help.attest_state import attestation_for

# Three unanswered requests with their pauses take about 20 minutes, a slow retry comes after 3 hours.
# Office gets the time to solve it alone before it disturbs the owner.
URGENT_AFTER, NORMAL_AFTER = timedelta(hours=1), timedelta(hours=4)
SELF_PICKUP_AFTER = timedelta(minutes=15)  # nobody hands these cards out, so there is nothing to wait for
_URGENT = 1
FILES_BUSY = "срочная, но ждёт карточку в работе: файлы у них общие или не указаны"  # nobody else would tell the owner
NO_QUOTA = "у всех подключённых исполнителей нет подтверждённого запаса подписки 10%"
NO_SERVER_QUOTA = "у серверных исполнителей нет подтверждённого запаса подписки 10%"
PER_PASS = 50  # each card takes several queries
# After these the card is free again. Updates of the row do not count: every pickup request makes one.
_FREED = ("claimed", "handoff_accept", "offer_accepted", "released", "lease_expired", "unblocked", "resumed",
          "answered", "ack_answer", "question_closed", "recovered", "start_approved", "wait_resolved")


@dataclass(frozen=True)
class WaitingCard:
    task_id: str
    fence: int  # grows with every lease, so a card that came back has another one
    title: str
    private: bool
    since: datetime
    reason: str | None
    external_wait: tuple[int, str, datetime] | None = None


async def _external_wait(db: AsyncSession, task: Task, answered: bool) -> tuple[int, str, datetime] | None:
    """A timer freed a deliberately parked card without resolving its recorded condition."""
    if task.auto_pickup or answered or task.waiting_reason is not None or not task.responsible:
        return None
    events = select(Event).where(Event.room == task.room, Event.task_id == task.task_id)
    returned = await db.scalar(events.where(
        Event.fencing_token == task.fencing_token, Event.source_kind == SERVICE,
        or_(and_(Event.kind == "watchdog_action", Event.agent == "watchdog",
                 Event.data["action"].as_string() == "pm_requeue"),
            and_(Event.kind == "lease_expired", Event.data["freed"].as_boolean().is_(True))),
    ).order_by(Event.id.desc()).limit(1))
    if not returned:
        return None
    data = returned.data or {}
    if returned.kind == "watchdog_action" and (
            data.get("auto_pickup") is not False or data.get("ci") or data.get("from") == "blocked"):
        return None
    wait = await db.scalar(events.where(Event.kind == "waiting", Event.id < returned.id)
                           .order_by(Event.id.desc()).limit(1))
    if not wait or wait.fencing_token is None or wait.fencing_token > task.fencing_token:
        return None
    seconds = (wait.data or {}).get("until_seconds")
    if type(seconds) is not int or not 60 <= seconds <= 604800:
        return None
    due = wait.at + timedelta(seconds=seconds)
    if returned.kind == "watchdog_action" and due > returned.at:
        return None
    # Only the lease modes that preserve a wait can account for a changed fence.
    if wait.fencing_token != task.fencing_token:
        carried = list(await db.scalars(events.with_only_columns(Event.fencing_token).where(
            Event.id > wait.id, Event.id < returned.id, Event.kind == "rebind",
            Event.data["mode"].as_string().in_(("rebind", "takeover")),
        ).order_by(Event.id)))
        if (len(carried) != task.fencing_token - wait.fencing_token
                or any(fence != wait.fencing_token + i for i, fence in enumerate(carried, 1))):
            return None
    # A fresh claim, new work, an explicit resolution or reassignment supersedes the wait.
    reassigned = and_(Event.kind == "metadata_updated", or_(
        Event.data["after"]["responsible"].as_string().is_distinct_from(
            Event.data["before"]["responsible"].as_string()),
        Event.data["auto_pickup"].as_boolean().is_(True),
        Event.data["after"]["auto_pickup"].as_boolean().is_(True)))
    if await db.scalar(events.with_only_columns(Event.id).where(Event.id > wait.id, or_(
            Event.kind.in_(("claimed", "handoff_accept", "offer_accepted", "progress", "unblocked",
                            "resumed", "recovered", "wait_resolved", "start_approved")),
            and_(Event.kind == "rebind", Event.data["mode"].as_string() == "renewed"),
            reassigned)).limit(1)):
        return None
    data = wait.data or {}
    owner = data.get("decision_owner")
    if owner and owner in (task.depends_on or ()):
        return None  # _free already confirmed the named dependencies are done
    if not owner and not data.get("ci"):
        # Older callers explicitly opted out of pickup before setting an unstructured wait.
        opt_out = await db.scalar(events.where(
            Event.id < wait.id, Event.fencing_token == wait.fencing_token, Event.agent == wait.agent,
            Event.kind == "metadata_updated", Event.data["auto_pickup"].as_boolean().is_not(None),
        ).order_by(Event.id.desc()).limit(1))
        if not opt_out or opt_out.data.get("auto_pickup") is not False:
            return None
    if not isinstance(owner, str) or not owner or owner in OWNER_LABELS:
        owner = task.responsible
    return wait.id, owner, due


async def _available_since(db: AsyncSession, task: Task, now: datetime) -> datetime:
    own = (Event.room == task.room, Event.task_id == task.task_id)
    marks = [task.created_at, task.lease_until, task.waiting_until, await snooze_until(db, task.room, task.task_id),
             await db.scalar(select(func.max(Event.at)).where(*own, or_(
                 Event.kind.in_(_FREED), Event.data["auto_pickup"].as_string().is_not(None))))]
    if task.depends_on:
        marks.append(await db.scalar(select(func.max(Event.at)).where(
            Event.room == task.room, Event.task_id.in_(task.depends_on), Event.kind == "done")))
    since = max(mark for mark in marks if mark)
    return await files_free_since(db, task, since, now) or since


async def _free(db: AsyncSession, task: Task, now: datetime) -> bool:
    """Nothing but the lack of an executor holds this card."""
    if (_unconfirmed_voice(task.refs) or await attestation_for(db, task.room, task.task_id)
            or await under_review(db, task) or not await _deps_done(db, task)):
        return False
    refusal = await check_new_lease(db, task, now, agent="vera", via="next")
    if refusal and refusal.code == "answer_unacked":  # the owner has answered, only an executor is missing
        refusal = await broker_run_refusal(db, task)
    return refusal is None


def shown_title(task: Task) -> str:
    """Titles of incoming messages and voice requests retell somebody's words, so they stay in Office."""
    kinds = {ref.get("kind") for ref in task.refs or () if isinstance(ref, dict)}
    if task.task_id.startswith("help-") or kinds & {"voice_event", "voice_command"}:
        name = "Голосовая просьба"
    elif task.task_id.startswith("vera-inbox-") or "event" in kinds:
        name = "Входящее"
    else:
        return task.title or "Без названия"
    return f"{name}, проект {task.project}" if task.project else name


async def _reason(db: AsyncSession, task: Task, answered: bool) -> str | None:
    if answered:
        if instead := answered_instead(await answered_questions(db, task)):
            return f"{instead} ответил на вопрос, но продолжить некому"
        return "вы ответили на вопрос, но продолжить некому"
    body = Item.body
    ticket = await db.scalar(select(body).where(
        Item.kind == "inbox_delivery", body["room"].as_string() == task.room,
        body["task"].as_string() == task.task_id).order_by(body["at"].as_string().desc()).limit(1)) or {}
    if warning := ticket.get("warning"):
        return f"назначен {await shown_name(db, task.responsible)}, но задачу не берёт. {warning.rstrip('.')}"
    if task.waiting_reason == ASSIGNED and task.responsible:
        return f"назначен {await shown_name(db, task.responsible)}, но задачу не берёт"
    if machine := await device_route.requested_machine(db, task):
        return ("работа нужна на нескольких устройствах, а одна сессия подтверждает только одно. Разделите карточку"
                if machine == "?" else f"нужен исполнитель на устройстве {machine.replace('|', ' или ')}")
    if ticket.get("exhausted") or ticket.get("state") == "escalated":
        return "исполнители не отвечают на запросы"
    if ticket.get("state") == "unroutable":
        return "назначенный исполнитель не подключён к Офису"
    if batch_mode() == "on" and await quota_waits.is_open(db, task.room, task.task_id):
        return NO_SERVER_QUOTA
    if ticket.get("state") in {"waiting_executor", "waiting_model"}:
        return "нет свободного исполнителя"
    return None


def _patience(task: Task) -> timedelta:
    if is_self_pickup(task.project):
        return SELF_PICKUP_AFTER
    return URGENT_AFTER if task.priority <= _URGENT else NORMAL_AFTER


async def _same_free_period(db: AsyncSession, task: Task, fence: int | None) -> bool:
    """Since the announcement nobody worked on the card: server executors gave it back at once, a session
    declined it from its batch."""
    if fence is None or not is_self_pickup(task.project):
        return False
    own = (Event.room == task.room, Event.task_id == task.task_id, Event.fencing_token > fence)
    taken = set(await db.scalars(select(Event.fencing_token).where(*own, Event.kind == "claimed")))
    returned = set(await db.scalars(select(Event.fencing_token).where(
        *own, Event.kind == "watchdog_action", Event.data["action"].as_string() == RETURNED)))
    return taken <= returned or taken <= returned | await untouched_fences(db, task.room, task.task_id, fence)


def _question(status: str):
    return exists().where(Question.room == Task.room, Question.task_id == Task.task_id, Question.status == status)


async def waiting_cards(db: AsyncSession, room: str, now: datetime, *, told: Mapping[str, int] | None = None,
                        after: str = "", self_pickup_only: bool = False) -> tuple[list[WaitingCard], str]:
    """Urgent cards first, then the longest wait. Work that is run in Jira is left out, as on the stall board.

    told holds the fences of announced cards. One pass checks PER_PASS cards with an id above after and
    returns the id to go on from, or an empty string once the list is over."""
    answered, told = _question("answered"), told or {}
    rows = await db.execute(select(Task.task_id, Task.fencing_token, answered).where(
        Task.room == room, Task.task_id > after, Task.recovery_hold.is_(False), _no_live_lease(now),
        # An answered question keeps its card blocked until an executor confirms the answer.
        or_(Task.status == "open", and_(Task.status == "blocked", answered)), not_(_question("open")),
        or_(Task.auto_pickup.is_(True), Task.waiting_reason == ASSIGNED, answered,
            and_(in_self_pickup(Task.project), Task.responsible.is_not(None), Task.waiting_reason.is_(None))),
        Task.waiting_decision_owner.is_(None), Task.pending_handoff_to.is_(None),
        in_self_pickup(Task.project) if self_pickup_only else true(),
        or_(Task.waiting_until.is_(None), Task.waiting_until <= now),
        or_(Task.created_at <= now - NORMAL_AFTER,
            and_(in_self_pickup(Task.project), Task.created_at <= now - SELF_PICKUP_AFTER),
            and_(Task.priority <= _URGENT, Task.created_at <= now - URGENT_AFTER))).order_by(Task.task_id))
    quota: bool | None = None  # one answer for the whole pass, it looks at every executor
    fresh = [(key, replied) for key, fence, replied in rows if told.get(key) != fence]
    projects, found = excluded_projects(), []
    for key, replied in fresh[:PER_PASS]:
        task = await db.get(Task, (room, key))
        if off_board(key, task.project, task.refs, projects) or not await _free(db, task, now):
            continue
        waits = await files_wait(db, task, now, lambda s, other: _free(s, other, now))
        if waits and task.priority != URGENT:
            continue
        since = await _available_since(db, task, now)
        if now - since < _patience(task) or await _same_free_period(db, task, told.get(key)):
            continue
        external = await _external_wait(db, task, replied)
        if external:
            found.append((task.priority > _URGENT, since, WaitingCard(
                key, task.fencing_token, "", is_personal(task), since, None, external)))
            continue
        if quota is None:
            quota = await nobody_has_room(db, (room, key))
        reason = FILES_BUSY if waits else NO_QUOTA if quota else await _reason(db, task, replied)
        found.append((task.priority > _URGENT, since, WaitingCard(
            key, task.fencing_token, shown_title(task), is_personal(task), since, reason)))
    cards = [card for *_, card in sorted(found, key=lambda entry: entry[:2])]
    return cards, fresh[PER_PASS - 1][0] if len(fresh) > PER_PASS else ""
