"""Reconcile overdue Office work without treating a notification as acceptance."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.delivery import coordinator, delivery_hold, selection
from vera_shared.office import device_route, fitness, pm_owner_choice
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_estimates import has_pm_ref, pm_rows
from vera_shared.office.pm_recovery import recover
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import block_review_reply
from vera_shared.room.attention import Attention
from vera_shared.room.claim_gate import answered_questions, check_new_lease
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.question_view import answered_instead
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.review_guard import (
    REVIEW_END,
    SUBMISSIONS,
    under_review,
    verification_event,
)
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard import (
    pm_completion,
    pm_ready_retries,
    pm_release_review,
    pm_review_wait,
    pm_sweep,
    pm_waiting,
)
from dashboard.console import pm_first_pass
from dashboard.console.areas import PERSONAL, AreaRules, area_of, load_rules
from dashboard.console.inbox import delivery_recovery
from dashboard.pm_self_pickup import free_ready_cards

log = logging.getLogger(__name__)
_MANAGER = selection.PM
_TERMINAL = ("done", "cancelled")
_ACTIONS = ("blocked_dispatch", "pm_followup")
_GRACE = timedelta(minutes=2)
_LIMIT = 4
_CHECK_LIMIT = 12  # include locked rechecks that produce no notice
_AUTO_LIMIT = 32
_rounds: dict[str, dict[str, None]] = {}


def _round(room, pending):
    # Retain only still-due keys. New arrivals join behind unfinished work.
    # This is scheduling state only. On restart the database rebuilds the full list.
    due = dict.fromkeys(key for _, key in pending)
    queue = {key: None for key in _rounds.get(room, {}) if key in due}
    queue.update(due)
    _rounds[room] = queue
    return queue


def _history(room: str, keys: list[str]) -> Select[Any]:
    """The last event of every kind on a card, and of every watchdog action. Older ones decide nothing."""
    kinds = (*SUBMISSIONS, *REVIEW_END, "watchdog_action", "blocked", "released", "answered",
             "review", "waiting", "question", "ack_answer", "handoff_offer", "rebind", "lease_expired")
    detailed = ["watchdog_action", "qa_fallback"]
    wanted, part = Event.kind.in_(kinds), (Event.kind == "watchdog_action", Event.data["action"].as_string())
    parts = [part]
    if pm_review_wait.engine_on():
        detailed += ["qa_submitted", "qa_running", pm_review_wait.RED]
        # A red CI belongs to its SHA, so each one stays.
        wanted = or_(wanted, and_(Event.kind == pm_review_wait.RED, Event.agent == pm_review_wait.WORKER))
        parts.append((Event.kind == pm_review_wait.RED, Event.data["sha"].as_string()))
    last = select(func.max(Event.id)).where(Event.room == room, Event.task_id.in_(keys), wanted).group_by(
        Event.task_id, Event.kind, case(*parts))
    detail = case((Event.kind.in_(detailed), Event.data))
    return select(Event.task_id, Event.id, Event.kind, detail, Event.at, Event.agent, Event.fencing_token).where(
        Event.id.in_(last)).order_by(Event.id.desc())


async def _verification_keys(db: AsyncSession, keys: list[str]) -> list[str]:
    # A marker is issued atomically with its PM document. The goal is an index
    # hint, never evidence itself; most sweeps need no journal lookup.
    return list(await db.scalars(select(Item.id).where(
        Item.kind == "office_pm", Item.id.in_(keys),
        Item.body["post_release_verification_goal"].as_string().is_not(None))))


def _verification_history(room: str, keys: list[str]) -> Select[Any]:
    return select(Event.task_id, func.max(Event.id)).where(
        Event.room == room, Event.task_id.in_(keys), verification_event()).group_by(Event.task_id)


async def _signals(db: AsyncSession, room: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    # A new QA revision resets escalation, while ordinary heartbeats do not.
    result: dict[str, dict[str, Any]] = {}
    stages: dict[str, tuple[str, datetime]] = {}
    reviews: dict[str, datetime] = {}
    changes: dict[str, tuple[str, datetime]] = {}
    manual: set[str] = set()
    resumed: set[str] = set()
    red: set[tuple[str, str]] = set()
    submitted: dict[str, dict[str, Any]] = {}
    replies: dict[str, tuple[int, int, int]] = {}
    marked = await _verification_keys(db, keys)
    verification = dict((await db.execute(_verification_history(room, marked))).all()) if marked else {}
    releases, fences = {}, {}
    for key, ident, kind, data, at, agent, fence in await db.execute(_history(room, keys)):
        if kind == "watchdog_action" and agent == "watchdog" and (data or {}).get("action") == block_review_reply.RELEASE_REPLY:
            replies[key] = (data.get("qa_revision"), fence, data.get("reply_id"))
            result.setdefault(key, {"at": at, "id": ident, "release_review": True})
            continue
        if (kind == "watchdog_action" and agent == "watchdog" and (data or {}).get("action") == "pr_release_wait"
                and key not in resumed and ident > verification.get(key, 0)):
            releases.setdefault(key, (data, at, fence))
        if kind == pm_review_wait.RED:
            if sha := pm_review_wait.red_sha(kind, agent, data):
                red.add((key, sha))
            continue
        if kind == "watchdog_action" and (data or {}).get("action") == "owner_question_review":
            reviews.setdefault(key, _time(data.get("checked_at")) or at)
            continue
        if kind in ("waiting", "question", "answered", "ack_answer"):
            changes.setdefault(key, (kind, at))
            if kind in ("question", "ack_answer"):
                continue
        if kind in REVIEW_END:
            resumed.add(key)
        if ident > verification.get(key, 0) and (kind in SUBMISSIONS or kind == "review" and key not in resumed):
            if key not in stages and kind == "qa_fallback" and (data or {}).get("manual"):
                manual.add(key)
            if key not in stages:
                submitted[key] = data or {}
                fences[key] = fence
                if kind == "qa_passed" and key in replies and replies[key][0] == ident:
                    result[key].update(reply_fence=replies[key][1], release_reply=replies[key][2])
            stages.setdefault(key, (kind, at))
        if key in result:
            continue
        if kind == "lease_expired":
            result[key] = {"at": at, "id": ident, "notified": True}
        elif kind != "watchdog_action":
            result[key] = {"at": at, "id": ident}
        elif (data or {}).get("action") in _ACTIONS:
            result[key] = {**data, "at": at, "id": ident, "noticed_stage": data.get("stage")}
        elif (data or {}).get("action") in ("checkpoint", "escalate"):
            result[key] = {"at": at, "id": ident, "notified": True}
    for key, evidence in releases.items():
        result.setdefault(key, {})["release"] = evidence
    for key, (stage, at) in stages.items():
        result[key].update(stage=stage, stage_at=at, manual=key in manual, review_fence=fences[key])
        if pm_review_wait.engine_on():
            result[key].update({"run": submitted[key].get("run"),
                                pm_review_wait.RED_CI: (key, submitted[key].get("sha")) in red})
    for key, checked in reviews.items():
        result.setdefault(key, {})["checked"] = checked
    for key, change in changes.items():
        result.setdefault(key, {})["change"] = change
    return result


def _time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value else None
        return parsed if parsed and parsed.tzinfo is None else None
    except (TypeError, ValueError):
        return None


def _owner_review(row: Task, label: Attention) -> bool:
    return label.state == "needs_owner" or (
        label.state != "answered" and row.waiting_decision_owner in {"owner", "dima"}
        and bool(row.waiting_until or row.waiting_reason))


def _review_due(row: Task, label: Attention, prior: dict[str, Any], now: datetime) -> datetime | None:
    kind, changed = prior.get("change", (None, None))
    start = label.since if label.state == "needs_owner" else changed
    due = (start or row.created_at) + timedelta(hours=1)
    checked = prior.get("checked")
    if checked:
        due = max(due, checked + timedelta(hours=6))
    # One answer may arrive while other questions are still open.
    if kind == "answered" and (not checked or changed > checked):
        due = changed + _GRACE
    if row.waiting_until:
        due = max(due, row.waiting_until)
    return due if due <= now else None


def _expired_block(row: Task, label: Attention, prior: dict[str, Any], now: datetime) -> bool:
    # A blocked row can retain its previous holder after the lease expires.
    # This authorizes a review only. The lease, holder and fencing token stay intact.
    return bool(row.status == "blocked" and label.state == "blocked"
                and row.waiting_until and row.waiting_until <= now
                and not row.waiting_decision_owner and not row.pending_handoff_to
                and not prior.get("stage_at")
                and (not row.lease_holder or row.lease_until and row.lease_until <= now))


def _too_early(row: Task, label: Attention, now: datetime) -> bool:
    """`_due` is None whatever the history says, so the history is not read."""
    if row.status in _TERMINAL or row.recovery_hold or label.owner_paused or label.question_with:
        return True
    if label.state == "answered":
        return (label.since or row.updated_at) + _GRACE > now
    if row.waiting_until:
        return row.waiting_until > now and not pm_completion.deployment_hint(row)
    if _owner_review(row, label) or not row.next_checkpoint_at or row.next_checkpoint_at <= now:
        return False
    # An unassigned card in the common queue keeps its own delivery deadlines in the history.
    return label.state in ("in_progress", "blocked", "paused") or label.state == "unassigned" and not row.auto_pickup


def _due(row: Task, label: Attention, prior: dict[str, Any], now: datetime) -> datetime | None:
    if row.status in _TERMINAL or row.recovery_hold or label.owner_paused:
        return None
    if label.question_with:
        return None  # PM, Duet or DOT has the question. They were asked for it already, a third message would add nothing
    if _owner_review(row, label):
        return _review_due(row, label, prior, now)
    if (prior.get("stage") == "release_check" and prior.get("stage_at")
            and label.state != "answered" and not row.pending_handoff_to
            and (not prior.get("at") or prior["at"] < prior["stage_at"])):
        return prior["stage_at"]
    if row.waiting_until and row.waiting_until > now and label.state != "answered":
        return None
    if (_expired_block(row, label, prior, now)
            and not (prior.get("block_review") and prior.get("checked_wait") == row.waiting_until.isoformat())):
        # A long reminder backoff must not postpone the first real review of an expired wait.
        return row.waiting_until
    if (row.waiting_until and row.waiting_until <= now and label.state in {"unassigned", "lease_expired"}
            and not prior.get("stage_at") and prior.get("checked_wait") != row.waiting_until.isoformat()
            and (prior.get("at") or row.created_at) < row.waiting_until):
        return row.waiting_until
    # A heartbeat alone is not progress. A timed plan is a deadline, not a permanent exemption.
    if label.state == "answered":
        due = (label.since or row.updated_at) + _GRACE
    elif prior.get("stage_at") and not pm_review_wait.with_developer(prior):
        due = pm_review_wait.due(prior, row.last_progress_at, urgent=row.priority == 0)
        if row.lease_holder and row.lease_until:
            due = min(due, row.lease_until)
        if row.next_checkpoint_at and row.next_checkpoint_at >= prior["stage_at"]:
            due = max(due, row.next_checkpoint_at)
    elif label.state == "in_progress":
        if row.next_checkpoint_at or pm_review_wait.with_developer(prior):
            return None
        due = (label.since or prior.get("at") or row.created_at) + pm_review_wait.GRACE
    elif label.state in ("blocked", "paused", "unassigned") and row.next_checkpoint_at:
        due = row.next_checkpoint_at
    elif label.state in ("lease_expired", "stale_progress"):
        due = label.since or row.lease_until or row.updated_at
    elif label.state == "handoff_pending":
        # The offer may be newer than the last progress report.
        due = max(prior.get("at") or row.updated_at, row.last_progress_at or row.created_at) + _GRACE
        if row.next_checkpoint_at:
            due = max(due, row.next_checkpoint_at)
    else:
        due = (label.since or row.updated_at) + _GRACE
    if prior.get("notified"):
        due = max(due, prior["at"] + timedelta(minutes=15))
    if (prior.get("stage") == "qa_passed" and prior.get("noticed_stage") == "qa_passed"
            and prior.get("parked") in (pm_waiting.COORDINATOR, pm_waiting.NOBODY)
            and label.state in {"unassigned", "lease_expired"}):
        # Backoff belongs to reminders, not to finding a listener for a stranded release.
        return due if due <= now else None
    if prior.get("action") in _ACTIONS:
        if (row.auto_pickup and label.state == "unassigned" and not prior.get("stage_at")
                and prior.get("state") == "unassigned" and not row.waiting_reason
                and not row.waiting_decision_owner and not row.waiting_until
                and not row.pending_handoff_to):
            # A new pickup deadline must supersede an earlier two-hour reminder.
            if row.next_checkpoint_at and prior["at"] < row.next_checkpoint_at <= now:
                return row.next_checkpoint_at
            if prior.get("delivery") or prior.get("pickup") or (
                    prior.get("attempt", 0) >= 2 and prior.get("dispatcher") == _MANAGER):
                due = prior["at"] + timedelta(minutes=15)
                if prior.get("delivery"):
                    due = _time(prior.get("due")) or due
                return due if due <= now else None
        due = max(due, _time(prior.get("due")) or prior["at"] + timedelta(minutes=15))
    return due if due <= now else None


_STEPS = {
    "review": "Уточни, кто принял работу на проверку и срок заключения.",
    "qa_submitted": "Проверь запуск ОТК по сданному SHA.",
    "qa_running": "Проверь результат запущенного ОТК, не запускай дубликат.",
    "qa_fallback": "Проверь, принял ли резервный проверяющий ОТК.",
    "qa_passed": ("ОТК пройден. Проверь CI и допуски, сразу проведи штатный выпуск и сверь фактическую версию. Уже слитый PR повторно не выпускать. "
                  + pm_completion.CLOSE),
    "qa_rejected": "Проверь возврат разработчику замечаний ОТК и срок нового SHA.",
    "qa_deployed": pm_completion.ACCEPT,
    "release_check": pm_completion.ACCEPT,
    "handoff_pending": "Получи подтверждение приёма передачи или подбери замену.",
    "answered": "Проверь, что исполнитель подтвердил ответ владельца.",
}


async def _request_review(db: AsyncSession, row: Task, now: datetime, external: bool,
                          prior: dict[str, Any]) -> bool:
    """Ask for a decision review without granting authority or changing the lease."""
    pick = await coordinator.choose(db, now, _MANAGER)
    if not pick.recipient:
        return False  # every coordinator is gone, the review waits for the first one to return
    target, live = pick.name, pick.live
    checked, (_, changed) = prior.get("checked"), prior.get("change", (None, None))
    if checked and not live and not (changed and changed > checked):
        # The first request still waits in Room and the owner sees the question itself.
        return False
    pending = (await db.execute(select(Question.qid, Question.status).where(
        Question.room == row.room, Question.task_id == row.task_id,
        Question.status.in_(("open", "answered"))).order_by(Question.qid))).all()
    opened = [qid for qid, status in pending if status == "open"]
    answered = [qid for qid, status in pending if status == "answered"]
    scope = "Только в рабочем контуре, без переноса данных в Офис. " if external else ""
    subject = "вопросы " + ", ".join(f"№{qid}" for qid in opened) if opened else "ожидание решения"
    body = (
        f"{target}, перепроверь {subject} владельца. {scope}"
        "Сверь исходник, новые ответы, правила проекта, зависимости и результат связанных задач. "
        "Если ответ получен, организуй подтверждение исполнителем. Если вопрос утратил смысл, "
        "попроси автора снять его с обоснованием и проверь продолжение работы. "
        "Если решение ещё нужно, зафиксируй причину в карточке без повторного сообщения владельцу. "
        "Не считай молчание согласием и не снимай ручное ожидание."
    )
    event = await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action",
                               agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                               text=body, data={"action": "owner_question_review", "checked_at": now.isoformat(),
                                                "open": opened, "answered": answered, "dispatcher": target})
    await add_message(db, room=row.room, task_id=row.task_id, message_id=f"pm-owner-review-{event.id}",
                      from_agent="watchdog", to_agent=pick.recipient, body=body, status="request")
    return True


async def _answer_recipient(db: AsyncSession, row: Task, now: datetime, *,
                            review=False, previous=None) -> tuple[str, str, str | None] | None:
    # The current holder can acknowledge directly. A replacement must make an explicit
    # claim, preserving the answer, lease fencing and all normal claim gates.
    if ((not review and (row.waiting_reason or row.waiting_until))
            or row.waiting_decision_owner or row.pending_handoff_to):
        return None
    if row.lease_holder and row.lease_until and row.lease_until > now:
        return row.holder_session or row.lease_holder, row.lease_holder, row.holder_instance
    if _unconfirmed_voice(row.refs) or not await _deps_done(db, row) or await under_review(db, row):
        return None
    if await device_route.requested_machine(db, row) or await check_new_lease(
            db, row, now, agent="watchdog", via="claim"):
        return None
    policy = await pm_owner_choice.policy_for(db, row)
    fixed = await pm_owner_choice.owner_assigned(db, row)
    if not row.auto_pickup and not fixed and not review:
        return None
    routes = await selection.pm_routes(
        db, now, row.project, row.title or "", skip_task=row.task_id,
        private=is_personal(row),
        manual=row.responsible if fixed else None, common_pool=bool(await delivery_hold.shared(db, row)),
        account=(policy or {}).get("executor_principal"), needs=await fitness.card_needs(db, row),
        models=(policy or {}).get("models") or ())
    # The dispatcher may have asked one of them already. A second session must not get the same card.
    for name in sorted(routes, key=lambda name: (name == previous, name != row.responsible)):
        route = routes[name]
        if not policy or not policy.get("executor_principal") or (
                policy.get("responsible") == name and policy["executor_principal"] == route.principal):
            return name, route.principal, route.instance_id
    return None


def _external(row: Task, rules: AreaRules) -> bool:
    return area_of(row, rules) != PERSONAL or any(
        isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ())


async def _signal(room: str, key: str, now: datetime, rules: AreaRules | None = None) -> bool | None:
    async with get_session() as db:
        row = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
        if row is None:
            return None  # busy or gone: no backoff, notice or delivery attempt
        if row.status in _TERMINAL:
            return False
        label = (await attention_map(db, [row], now))[room, key]
        if not _owner_review(row, label) and await pm_first_pass.pending_admission(db, row, now):
            return False
        # The durable PM preparation owns this incident; a second coordinator cannot issue it.
        if ((row.created_by == "intake" or has_pm_ref(row.task_id, row.refs or ())) and not _owner_review(row, label)
                and (await pm_rows(db, [row])).get((room, key), {}).get("estimate_pending")):
            return False
        prior = (await _signals(db, room, [key])).get(key, {})
        if not pm_completion.supervise(row, label, prior) or _due(row, label, prior, now) is None:
            return False
        attempt = min(6, int(prior.get("attempt", 0)) + 1)
        due = now + timedelta(minutes=min(120, 15 * 2 ** (attempt - 1)))
        external = _external(row, rules or load_rules())
        if await attestation_for(db, room, key):
            return False
        if _owner_review(row, label):
            return await _request_review(db, row, now, external, prior)
        checked_wait = row.waiting_until if row.waiting_until and row.waiting_until <= now else None
        self_queue = is_self_pickup(row.project)
        if prior.get("stage") == "qa_deployed" and not await pm_completion.current_delivery(db, row):
            if self_queue:
                return False
            # A stale delivery can require a check but never an acceptance request.
            prior["stage"] = "review"
        acceptance = prior.get("stage") in ("qa_deployed", "release_check")
        release = prior.get("stage") == "qa_passed"
        recovered = None if external or self_queue or acceptance or release else await recover(db, row, label, now)
        review = not self_queue and not acceptance and _expired_block(row, label, prior, now)
        if review:
            due = now + timedelta(minutes=15)
            if not external and await block_review_reply.acknowledged(db, row, prior):
                row.next_checkpoint_at = due
                return True
        handoff = self_queue and label.state == "handoff_pending"
        stage = label.state if label.state == "answered" or handoff else prior.get("stage", label.state)
        pickup = bool(not external and not self_queue and row.auto_pickup and label.state == "unassigned" and attempt > 1
                      and not row.waiting_until and not row.waiting_decision_owner and not row.waiting_reason
                      and not row.pending_handoff_to and not prior.get("stage_at") and await _deps_done(db, row)
                      and not await pm_owner_choice.owner_assigned(db, row))
        pick = await coordinator.choose(db, now, _MANAGER if pickup or attempt == 1 else DISPATCHER)
        target, live = pick.name, pick.live
        parked = reviewer = None
        private = (row.status == "blocked" and stage == "blocked" and not external
                   and is_personal(row))
        if private or review and not external:
            if review and not await _deps_done(db, row):
                parked = pm_waiting.DEPENDENCIES
            elif private or is_personal(row):
                parked = pm_waiting.PRIVATE
            else:
                reviewer = await _answer_recipient(db, row, now, review=True, previous=prior.get("reviewer"))
                parked = None if reviewer else pm_waiting.REVIEWER
        action = ("Проверь ответственного только в рабочем контуре. Данные в Офис не переноси."
                  if external else
                  "Сверь прогресс, доступы и зависимость. Подтверди приём или организуй передачу "
                  "без прерывания действующей аренды. Укажи результат и срок следующей проверки.")
        if not external:
            if handoff:
                action = "Проверь приём передачи. Сохрани аренду и назначение, не запускай повторную выдачу."
            elif recovered:
                action = f"{recovered}. Карточка открыта. Проверь подбор или согласуй передачу."
            elif stage in _STEPS:
                action = (pm_review_wait.step(prior) or _STEPS[stage]) + " Сохрани исходную карточку и действующую аренду."
            elif self_queue or stage == "in_progress":
                action = pm_completion.PROGRESS
        recipient, message_status = pick.recipient, "blocked"
        addressed = None
        if reviewer:
            target, recipient, _ = reviewer
            message_status = "request"
            action = ("Проверь причину блокировки после истечения срока. Подтверди результат "
                      "в карточке или укажи препятствие и новый срок. Это только проверка. "
                      "Не запускай процессы и не меняй назначение.")
        if pickup:
            message_status = "request"
            action = ("Повторный подбор без подтверждения. Проверь связь исполнителя и лимиты. "
                      "Подключи разрешённый резерв или укажи причину простоя. Не меняй права доступа.")
        instead = answered_instead(await answered_questions(db, row)) if stage == "answered" else None
        if instead:
            action = action.replace("ответ владельца", f"ответ {instead}")
        if stage == "answered" and not external:
            if addressed := await _answer_recipient(db, row, now):
                target, recipient, _ = addressed
                message_status = "request"
                action = (f"{instead or 'Владелец'} ответил. Проверь действующую аренду. Если она закончилась, "
                          "возьми карточку явно. Подтверди ответ в карточке и продолжи работу.")
            else:
                action = (f"Ответ {instead or 'владельца'} получен. Пока нет доступного исполнителя, который может "
                          "подтвердить его. Подбери замену по правилам проекта.")
        backup = None
        if (release and stage == "qa_passed" and not external and prior.get("release_reply")
                and prior.get("reply_fence") == row.fencing_token):
            action = (f"Получен отчёт о проверке №{prior['release_reply']}. Сверь факты и назначь следующий шаг. "
                      "Отчёт не подтверждает приёмку или выпуск.")
        elif (release and stage == "qa_passed" and not live and not external
              and label.state in {"unassigned", "lease_expired"}):
            backup = await pm_release_review.backup(db, row, now, prior)
            if backup:
                target, recipient, message_status = backup.name, backup.principal, "request"
                action, due = backup.instruction, now + timedelta(minutes=15)
            elif prior.get("release_review"):
                # Leave the overdue check visible. Do not alternate between the same
                # unanswered request and the unavailable coordinator.
                return False
        silent = parked is not None
        if not (silent or reviewer or addressed or live or backup):
            parked = pm_waiting.COORDINATOR if recipient else pm_waiting.NOBODY
        if (not recovered and prior.get("noticed_stage") in (None, stage)
                and pm_waiting.unchanged(prior, parked, label.state)):
            return False
        if (not backup and not handoff and not row.responsible and pick.owner and not external
                and not recovered and label.state != "answered"):
            row.responsible = pick.owner
        # A silent recheck must not move the deadline without a new recorded decision.
        if (not row.lease_holder or not row.lease_until or row.lease_until <= now) and (
                review or not row.next_checkpoint_at or row.next_checkpoint_at <= now):
            row.next_checkpoint_at = None if parked == pm_waiting.PRIVATE else due
        if not handoff and not external and not is_personal(row) and not (row.next_action or "").strip() and (
                acceptance or self_queue or stage == "in_progress"):
            row.next_action = action
        body = f"{target}, до {due:%d.%m %H:%M} UTC проверь карточку. {action}"
        data = {"action": "pm_followup", "due": due.isoformat(), "state": label.state,
                "responsible": row.responsible, "attempt": attempt, "dispatcher": target,
                "stage": stage, "recovered": bool(recovered)}
        if backup:
            data.update(release_review=True, reviewer=backup.name, reviewer_instance=backup.instance,
                        reviewer_epoch=backup.epoch,
                        reviewer_principal=backup.principal, qa_revision=backup.revision)
        if pickup:
            data["pickup"] = True
        if parked:
            data["parked"] = parked
        if checked_wait:
            data["checked_wait"] = checked_wait.isoformat()
        if review:
            data.update(block_review=True, reviewer=reviewer[0] if reviewer else None)
            if reviewer:
                data.update(reviewer_principal=reviewer[1], reviewer_instance=reviewer[2])
        text = pm_waiting.REASONS[parked] if silent else body
        if parked == pm_waiting.COORDINATOR:
            text = f"{action} {pm_waiting.ABSENT}"
        elif parked == pm_waiting.NOBODY:
            text, silent = f"{action} {pm_waiting.GONE}", True
        event = await record_event(db, room=room, task_id=key, kind="watchdog_action", agent="watchdog",
                                   source_kind=SERVICE, text=text, data=data, fencing_token=row.fencing_token)
        if silent:
            return True
        await add_message(db, room=room, task_id=key, message_id=block_review_reply.request_id(room, key, event.id),
                          from_agent="watchdog", to_agent=recipient, body=body, status=message_status)
        return True


async def reconcile_office(now: datetime | None = None) -> list[str]:
    now = now or utc_naive_now()
    room = office_room()
    await pm_sweep.optional("first_pass", lambda: pm_first_pass.start(now))
    await pm_sweep.optional("free_ready_cards", lambda: free_ready_cards(now))
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(
            Task.room == room, Task.status.not_in(_TERMINAL))))
        sweep = pm_sweep.Sweep(total=len(rows))
        if not rows:
            _rounds.pop(room, None)
            sweep.report(0)
            return []
        labels = await attention_map(db, rows, now)
        rows = [row for row in rows if not _too_early(row, labels[room, row.task_id], now)]
        rows = [row for row in rows if _owner_review(row, labels[room, row.task_id])
                or not await pm_first_pass.pending_admission(db, row, now)]
        sweep.early = sweep.total - len(rows)
        signals = await _signals(db, room, [row.task_id for row in rows]) if rows else {}
        rows = [row for row in rows if pm_completion.supervise(
            row, labels[room, row.task_id], signals.setdefault(row.task_id, {}))]
        sweep.excluded = sweep.total - sweep.early - len(rows)
        self_queue = {row.task_id for row in rows if is_self_pickup(row.project)}
        # On the first round explicit deadlines precede missing checkpoints. _round
        # retains the unfinished tail ahead of new arrivals on subsequent passes.
        implicit = {row.task_id for row in rows if labels[room, row.task_id].state == "in_progress"
                    and not row.next_checkpoint_at and not signals[row.task_id].get("stage_at")}
        pending = sorted(((due, row.task_id) for row in rows
                          if (due := _due(row, labels[room, row.task_id], signals[row.task_id], now))),
                         key=lambda item: (item[1] in implicit, item))
        sweep.due = len(pending)
        sweep.scheduled = len(rows) - sweep.due
        automatic = {row.task_id for row in rows if row.task_id not in self_queue and row.auto_pickup and row.status == "open"
                     and labels[room, row.task_id].state == "unassigned"
                     and not signals.get(row.task_id, {}).get("stage_at")}
        candidates = {row.task_id for row in rows if row.task_id in automatic
                      and row.responsible in pm_owner_choice.PENDING_ASSIGNEES and not is_personal(row)}
    retries, sent, attempted = {}, [], set()

    async def retry_ready() -> None:
        async with get_session() as db:
            retries.update(await pm_ready_retries.waiting(db, room, candidates))
        await pm_ready_retries.run(room, retries, sent, attempted)

    if candidates and not await pm_sweep.optional("retry_ready", retry_ready, timeout_s=12):
        sweep.errors += 1
    # A failed search and the reminder schedule have different clocks. Never run both on one snapshot.
    sweep.attempted += sum(key in attempted for _, key in pending)
    pending = [(at, key) for at, key in pending if key not in retries]
    rules = load_rules()
    notices = checks = 0
    queue = _round(room, pending)
    due = {key: at for at, key in pending}
    notified = []
    for key in list(queue):
        try:
            if key in automatic:
                if checks >= _AUTO_LIMIT or pm_waiting.paused(room, key, due[key], now):
                    continue
                checks += 1
                sweep.attempted += 1
                queue[key] = queue.pop(key)
                if await delivery_recovery.recheck_delivery(room, key, dispatch=True):
                    # An unchanged result leaves no event, so the due time stays the same as well.
                    pm_waiting.pause(room, key, due[key], now)
                    sent.append(key)
                    continue
            prior = signals.get(key, {})
            if notices >= _LIMIT or len(notified) >= _CHECK_LIMIT or pm_waiting.resting(room, key, prior, now):
                continue
            notified.append(key)
            if key not in automatic:
                sweep.attempted += 1
            # Rotate before waiting: cancellation must not pin the head of the next pass.
            queue[key] = queue.pop(key)
            noticed = await _signal(room, key, now, rules)
            if noticed is None:
                sweep.busy += 1
                continue
            if noticed:
                notices += 1
                sent.append(key)
            else:
                pm_waiting.rest(room, key, prior, now)
            if (key not in self_queue and not prior.get("stage_at") and (noticed or prior.get("parked"))
                    and labels[room, key].state in {"unassigned", "lease_expired", "blocked"}):
                await delivery_recovery.recheck_delivery(room, key)
        except Exception as exc:  # noqa: BLE001 - isolate this card and log only the error class
            sweep.errors += 1
            log.warning("Cannot schedule Office PM check: %s", type(exc).__name__)
        if notices >= _LIMIT and checks >= _AUTO_LIMIT:
            break
    # Rotate attempted notices behind tasks that only got a dispatch attempt.
    for key in notified:
        queue[key] = queue.pop(key)
    sweep.report(len(sent))
    return sent
