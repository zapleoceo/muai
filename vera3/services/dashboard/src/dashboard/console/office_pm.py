"""One durable pre-Room queue for Office development briefs."""
from __future__ import annotations

import hashlib
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.delivery import delivery_issue, selection
from vera_shared.llm.agent_registry import get_agent
from vera_shared.llm.templates_dashboard import TEMPLATES
from vera_shared.office import (
    common_pool,
    fitness,
    pm_engine,
    pm_lease_refusal,
    pm_owner_choice,
)
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.full_brief import ACTION, WRITER, card_step
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import keep_request
from vera_shared.office.pm_ci_provenance import ci_provenance
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION
from vera_shared.office.pm_intake import ACTIVE as ACTIVE
from vera_shared.office.pm_intake import FAILED as FAILED
from vera_shared.office.pm_intake import KIND as KIND
from vera_shared.office.pm_intake import enqueue as enqueue
from vera_shared.office.pm_intake import required as required
from vera_shared.office.pm_owner_choice import CHOOSING as CHOOSING
from vera_shared.office.pm_owner_choice import ISSUED as ISSUED
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.office.pm_owner_choice import UNPREPARED as UNPREPARED
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_block, pause_state, snooze_until
from vera_shared.room.personal import is_personal, private_project, private_recipient
from vera_shared.room.privacy import initial_mark
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.room.task_open import open_in_session
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console import pm_brief, pm_first_pass
from dashboard.console.studio_team import state as st

ENDED = ("done", "failed", "cancelled")  # final states of an engine event
EXISTS = "Карточка уже есть"
CLOSED = "closed"  # stopped on purpose: not a failure, not shown among the preparations
STOPPED = "Обработка остановлена"  # the reason of a record whose event ended without an error text
STOPPED_REASON = "Остановлено владельцем: подготовка ТЗ не нужна, закрыто с этой причиной"
HELP = "help-"
PREPARATION_FAILED = ("Подготовка ТЗ остановлена. Проверь причину в записи PM и возобнови подготовку "
                      "этой карточки либо зафиксируй решение в ней. Без оценки карточку не передавать.")
Row = dict[str, Any]
log = logging.getLogger(__name__)


async def preparing(task_id: str) -> bool:
    return (await st.require(KIND, task_id))["state"] in ACTIVE


async def _policy(project: str, db=None):
    from vera_shared.inbox.policy import load_policy
    return await load_policy(project, "pm", db)


async def _version() -> dict:
    entry = await get_agent("pm", runtime=True)
    return {"prompt_version": str(entry["version"]),
            "prompt_hash": hashlib.sha256((TEMPLATES["pm"] + "\n" + entry["prompt"]).encode()).hexdigest()}


def _after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def waits_quota(event: dict) -> bool:
    """The event only waits for the subscription quota, no request is in flight."""
    return event["state"] == "queued" and bool(event.get("waits"))


async def executor(db, live: dict, lacking: Counter | None = None) -> tuple[str, Any, dict | None] | None:
    """Who gets this brief now: the name, the route and the reason for the common pool.

    In a self-pickup project the card goes to the queue at once: no route, nobody to wait for.
    The brief's families and the needs of the request choose the session, the same as on every later hand-out.
    lacking collects what the live sessions miss, for the reason of the wait."""
    if is_self_pickup(live["project"]):
        return (PM_WAITING_ASSIGNEE if live.get("ci_event_id") else SERVER_DISPATCHER), None, None
    project, goal = live["project"], live["title"] + " " + live["goal"]
    pool = (None if common_pool.device_closed(project, live["title"], live["goal"])
            else common_pool.evidence(project, live["id"], private_project(project)))
    needs = None
    if live.get("ci_deploy_review") and (card := await db.get(Task, (office_room(), live["id"]))):
        needs = await fitness.card_needs(db, card)
    routes = await selection.pm_routes(db, utc_naive_now(), project, goal, common_pool=bool(pool),
                                       skip_task=live["id"], needs=needs, models=live.get("models") or (),
                                       lacking=lacking)
    target = next((name for name in routes if name != selection.PM), None)
    return (target, routes[target], pool if routes[target].pooled else None) if target else None


async def _ci_preparation_allowed(db, card: Task, live: dict) -> bool:
    """Don't replace an owner's decision or an already started/reviewed incident with a PM brief."""
    return (await ci_provenance(db, card, live)
            and card.status == "open" and not card.lease_holder
            and not card.pending_handoff_to
            and not card.waiting_decision_owner and not card.waiting_until
            and card.responsible in (None, PM_WAITING_ASSIGNEE)
            and card.waiting_reason in (None, MISSING_ESTIMATE)
            and not any((await pause_state(db, card.room, card.task_id)).values())
            and not await pm_owner_choice.owner_assigned(db, card)
            and not await under_review(db, card))


async def _hold_linked_ci(db, card: Task, live: dict) -> bool:
    """If another real card now covers this verified failure, prepare no second job."""
    from vera_shared.office.mail_intake.repository import linked_development

    proof = await db.get(Event, live["ci_event_id"])
    source = await linked_development(db, proof.data or {}, incident_id=card.task_id)
    if not source:
        return False
    reason = f"Ждёт: результат карточки {source} и подтверждение GitHub. Отдельная работа не нужна."
    card.responsible, card.auto_pickup = PM_WAITING_ASSIGNEE, False
    card.waiting_reason, card.waiting_decision_owner = reason, PM_WAITING_ASSIGNEE
    card.next_action, card.updated_at = reason, utc_naive_now()
    await record_event(db, room=card.room, task_id=card.task_id, kind="metadata_updated", agent=WRITER,
                       source_kind="service", text=reason, data={"ci_event_id": proof.id,
                       "ci_source_task_id": source, "action": "ci_source_hold"})
    await st.put(KIND, live["id"], dict(live, state="ready", reason=reason,
                                       ci_source_task_id=source, responsible=PM_WAITING_ASSIGNEE))
    return True


def _brief_ready(live: dict) -> bool:
    return bool(live.get("brief") and live.get("work_estimate"))


async def already_issued(db, live: dict) -> bool:
    """The card exists, so the assignment is issued. The card itself is not touched."""
    key = live["id"]
    ci = bool(live.get("ci_event_id"))
    room_order = "room_event_id" in live
    # Never wait for a Room writer while holding the shared Studio lock.
    lock = {"skip_locked": True} if room_order else ci
    if not (card := await db.get(Task, (office_room(), key), with_for_update=lock, populate_existing=bool(lock))):
        if room_order:
            return True
        return ci  # a removed incident must not be recreated by a late PM answer
    was_taken = room_order and bool(card.fencing_token)
    if live.get("estimate_pending") and card.status in LIVE_STATUSES and not was_taken:
        if room_order:
            if not await pm_first_pass.current(db, card, live, refresh_locked=True):
                return True
            # Research can run with open dependencies. Keep the accepted result until delivery is safe.
            return _brief_ready(live) and not await _deps_done(db, card)
        if ci and not await _ci_preparation_allowed(db, card, live):
            return True
        now = utc_naive_now()
        if card.status != "open" or card.lease_holder or (await owner_block(db, card)).active:
            return True
        until = await snooze_until(db, card.room, key)
        if until is not None and until > now:
            return True
        return ci and await _hold_linked_ci(db, card, live)
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False, reason=EXISTS))
    await st.put(KIND, key, dict(live, state="ready", reason=EXISTS, responsible=card.responsible,
                                **({"estimate_pending": False} if ci or was_taken else {})))
    return True


async def _prepare_estimate(db, live: dict, refs: list[dict], card: Task | None) -> None:
    key, room = live["id"], office_room()
    if card is None:
        _, created = await open_in_session(db, room=room, task_id=key, agent="office_dashboard",
            title=live["title"], project=live["project"], priority=live["priority"], auto_pickup=False,
            responsible=PM_WAITING_ASSIGNEE, next_action=card_step(live["brief"]), refs=refs,
            waiting_reason=MISSING_ESTIMATE)
        if not created:
            raise ValueError("room task id conflict")
        if live["event_id"] is not None:
            await keep_request(db, room, key, live["event_id"])
        if card_step(live["brief"]) != live["brief"]:
            await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                               source_kind="service", text=live["brief"], data={"action": ACTION})
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=MISSING_ESTIMATE, data={"estimate_pending": True})
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=True, reason=MISSING_ESTIMATE))
    await st.put(KIND, key, dict(live, state="retry", stage=PREPARATION, reason=MISSING_ESTIMATE,
        estimate_pending=True, responsible=card.responsible if card else PM_WAITING_ASSIGNEE,
        work_estimate=None, brief=None,
        broker_key=None, broker_job=None, broker_context=None, engine=None,
        until=_after(60 if live.get("estimate_draft") else 600),
        attempts=live.get("attempts", 0) + 1))


async def _record_estimate(db, key: str, estimated: dict) -> None:
    await record_event(db, room=office_room(), task_id=key, kind="metadata_updated", agent=WRITER,
                       source_kind="service", text=estimated["reason"],
                       data={"pm_work_estimate": estimated, "estimate_pending": False})


async def restore_estimates() -> None:
    """A free card issued without an estimate gets the fallback one: no cloud launch takes it otherwise."""
    async with st.atomic(), st._use() as db:
        found = await db.execute(select(Item.id, Item.body).join(Task, Task.task_id == Item.id).where(
            Item.kind == KIND, Item.body["state"].as_string() == "ready",
            Item.body["stage"].as_string().in_((CHOOSING, ISSUED)),
            Item.body["work_estimate"]["hours"].as_string().is_(None),
            Task.room == office_room(), Task.status == "open", Task.auto_pickup.is_(True),
            Task.lease_holder.is_(None)).with_for_update(of=Task, skip_locked=True))
        for key, live in found.all():
            estimated = pm_brief.fallback_estimate(live)
            await _record_estimate(db, key, estimated)
            await st.put(KIND, key, dict(live, work_estimate=estimated, estimate_pending=False))


async def issue(db, live: dict, *, unprepared: bool = False) -> None:
    """Open the Room card with a ready brief. Joins the caller's `st.atomic()`.

    `unprepared`: preserve the incoming order while PM has no usable estimate."""
    live = dict(live, work_estimate=pm_brief.valid_estimate(live.get("work_estimate")))
    if await already_issued(db, live):
        if (_brief_ready(live)
                and (saved := await st.require(KIND, live["id"]))["state"] in ACTIVE
                and saved["attempts"] == live["attempts"] and saved.get("engine") == live.get("engine")):
            # A pause during HTTP must not discard an accepted draft or start another model turn.
            reason = "ТЗ готово, ожидается закрытие зависимостей или снятие ограничения"
            await st.put(KIND, live["id"], dict(live, engine=None, attempts=live["attempts"] + 1,
                                               state="retry", reason=reason))
        return
    key, room = live["id"], office_room()
    refs = [{"kind": "source", "ref": "office_pm:" + key}]
    if live["event_id"] is not None:
        refs.append({"kind": "event", "ref": str(live["event_id"])})
    pending = bool(live.get("estimate_pending"))
    previous = await db.get(Task, (room, key), with_for_update=True, populate_existing=True) if pending else None
    if previous and (previous.status != "open" or previous.lease_holder or previous.project != live["project"]):
        raise ValueError("preparation card changed before delivery")
    if live.get("ci_event_id") and not previous:
        return
    if not _brief_ready(live):
        if unprepared:
            live["estimate_draft"] = None
        await _prepare_estimate(db, live, refs, previous)
        return
    lacking: Counter = Counter()
    # Room already has a delivery lifecycle. Its worker locks the ticket before the task,
    # checks holds, and reserves the slot atomically with the first addressed request.
    room_order = "room_event_id" in live
    pinned = previous.responsible if room_order and previous else None
    if pinned in pm_owner_choice.PENDING_ASSIGNEES:
        pinned = None
    if pinned:
        found = (pinned, None, None)
        live = dict(live, manual=pinned)
    elif room_order:
        found = (SERVER_DISPATCHER, None, None) if is_self_pickup(live["project"]) else None
    else:
        found = None if unprepared else await executor(db, live, lacking)
    waiting_assignee = (SERVER_DISPATCHER if not live.get("ci_event_id")
                        and (unprepared or private_project(live["project"])) else PM_WAITING_ASSIGNEE)
    target, route, pool = found or (waiting_assignee, None, None)
    binding = {}
    if route and waiting_assignee == PM_WAITING_ASSIGNEE:
        binding = await pm_owner_choice.executor_binding(db, route.instance_id, route.epoch, route.principal)
        if binding is None:
            found, target, route, pool, binding = None, waiting_assignee, None, None, {}
    waiting = None
    if not found and not unprepared:
        reason = "Подбор продолжит диспетчер." if room_order else waiting_reason(live, lacking)
        waiting = f"{CHOOSING}. {reason}"
    stage = UNPREPARED if unprepared else CHOOSING if waiting else ISSUED
    why = selection.route_reason(route) if route and live.get("models") else None
    if route and live.get("models") and route.below and live["trusted"]:
        live = dict(live, qa_required=True)  # a model below the brief is checked by QA, as the reason says
    live = dict(live, executor_model=route.model if route else None,
                executor_principal=route.principal if route else None, access_required=live["trusted"] or room_order,
                executor_reason=why, **binding)
    step = card_step(live["brief"])
    if previous is not None:
        task = previous
        if not pinned:
            task.auto_pickup, task.responsible, task.next_action, task.brief = True, target, step, live["brief"]
        if task.waiting_reason == MISSING_ESTIMATE and not task.waiting_decision_owner:
            task.waiting_reason = None
            task.waiting_until = None
        task.updated_at = utc_naive_now()
    else:
        _, created = await open_in_session(db, room=room, task_id=key, agent="office_dashboard",
            title=live["title"], project=live["project"], priority=live["priority"], auto_pickup=True,
            responsible=target, next_action=step, refs=refs)
        if not created:
            raise ValueError("room task id conflict")
        task = await db.get(Task, (room, key), with_for_update=True)
    await _record_estimate(db, key, live["work_estimate"])
    if pinned or step != live["brief"]:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=live["brief"], data={"action": ACTION})
    if previous is None and live["event_id"] is not None:
        await keep_request(db, room, key, live["event_id"])
    if live["qa_required"]:
        await record_event(db, room=room, task_id=key, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", **{k: live[k] for k in (
                               "complexity", "models", "qa_required", "decision_reason", "executor_model")},
                               **({"ci_event_id": live["ci_event_id"]} if live.get("ci_event_id") else {})})
    if waiting:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=waiting,
                           data={"delivery": "awaiting_executor", "responsible": target})
    if why:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent="office_dashboard",
                           source_kind="service", text=why,
                           data={"executor_model": route.model, "models": live["models"], "quota": route.quota,
                                 "reserve": route.reserve, "below": route.below})
    if route:
        now = utc_naive_now()
        task.next_checkpoint_at = now + delivery_issue.ACK
        await delivery_issue.issue_initial_pm(db, task, route.principal, now, pool=pool)
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            if source.isdecimal() and int(source) != live["event_id"]:
                from vera_shared.inbox.routing_gate import notify
                if not await notify(db, task, int(source)):
                    raise ValueError("PM fact does not match the task")
            label = "Прямое поручение" if live["trusted"] else "Просьба из входящих"
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False,
                                                    reason=UNPREPARED if unprepared else waiting or f"{label} · ТЗ готово"))
    await st.put(KIND, key, dict(live, state="ready", responsible=target, stage=stage, estimate_pending=False,
                                 estimate_draft=None,
                                 reason=waiting or stage + (" · " + why if why else "")))


async def give_up(key: str, reason: str, *, notification_only: bool = False) -> None:
    """Stop preparation, retain its receipt and bring it to the coordinators' attention atomically."""
    live = await st.require(KIND, key)
    if live["state"] not in ACTIVE:
        return
    async with st._use() as db:
        card = None
        if "room_event_id" in live:
            card = await db.get(Task, (office_room(), key), with_for_update={"skip_locked": True},
                                populate_existing=True)
            if (card is None or await under_review(db, card)
                    or not await pm_first_pass.current(db, card, live, refresh_locked=True)):
                return  # a changed goal starts its own attempt, while a busy or paused card is revisited
        live = await st.put(KIND, key, dict(live, state=FAILED, reason=reason, notification_only=notification_only))
        for source in live["sources"]:
            receipt = await st.find(repo.RECEIPT, source)
            if receipt and receipt.get("task_id") == key:
                await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False, reason=f"ТЗ не готово. {reason}"))
        if card is not None:
            await record_event(db, room=card.room, task_id=key, kind="metadata_updated", agent=WRITER,
                               source_kind="service", text=PREPARATION_FAILED, data={"action": "pm_preparation_failed"})
            await _failure_notice(db, key, f"Карточка {key} сохранена. {PREPARATION_FAILED}", task_id=key)
            extra = {"help_card": None}
        else:
            extra = await _escalate(db, live, reason, notify=True)
    if extra:
        await st.put(KIND, key, dict(live, **extra))


def help_id(key: str) -> str:
    return HELP + key


async def _failure_notice(db: AsyncSession, key: str, body: str, *, task_id: str | None = None,
                          existing: bool = False) -> None:
    """Once per record and recipient: a second stop of the same record must not undo its help card."""
    prefix = "pm-preparation-card" if existing else "pm-brief-failed"
    ids = {principal: f"{prefix}-{key}-{principal}" for principal in pm_engine.PRIVATE_RECIPIENTS}
    sent = set(await db.scalars(select(Message.message_id).where(
        Message.room == office_room(), Message.message_id.in_(ids.values()))))
    for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
        if ids[principal] in sent:
            continue
        await add_message(db, room=office_room(), task_id=task_id, from_agent=pm_engine.PM,
                          to_agent=principal, status="blocked", message_id=ids[principal], body=f"{name}, {body}")


async def _unassigned_failure_notice(db: AsyncSession, live: dict, reason: str) -> None:
    key = live["id"]
    then = ("Поручение нужно повторить." if live["trusted"] else
            "Источник не доверенный, поэтому без ТЗ оно в общий пул не передаётся. "
            f"Если работа нужна, откройте карточку {key} сами.")
    await _failure_notice(db, key, f"подготовка ТЗ {key} остановлена. Проект: {live['project']}. "
                                  f"Причина: {reason}. {then}")


async def _keep_preparation(db: AsyncSession, live: dict, card: Task) -> None:
    if (not live.get("estimate_pending") or card.project != live["project"] or card.status != "open"
            or card.lease_holder or card.pending_handoff_to
            or card.waiting_reason != MISSING_ESTIMATE or (await owner_block(db, card)).active
            or await under_review(db, card)):
        return
    now = utc_naive_now()
    until = await snooze_until(db, card.room, card.task_id)
    if until and until > now:
        return
    card.next_action, card.updated_at = PREPARATION_FAILED, now
    await record_event(db, room=card.room, task_id=card.task_id, kind="metadata_updated", agent=WRITER,
                       source_kind="service", text=PREPARATION_FAILED, data={"action": "pm_preparation_failed"})
    if not private_project(live["project"]) or is_personal(card):
        await _failure_notice(db, card.task_id, PREPARATION_FAILED, task_id=card.task_id, existing=True)


async def _escalate(db: AsyncSession, live: dict, reason: str, *, notify: bool = False) -> dict | None:
    """Keep the original card or create a scoped help card when none exists.

    It never carries the text of the assignment: an outside text must not reach the executors without a brief.
    A card that cannot be opened leaves the record without `help_card`, so `escalate_failed` tries again."""
    key, card = live["id"], help_id(live["id"])
    if original := await db.get(Task, (office_room(), key), with_for_update=True, populate_existing=True):
        if live.get("ci_event_id"):
            if notify and (not private_project(live["project"]) or is_personal(original)):
                await _failure_notice(db, key, f"Карточка {key} сохранена. {PREPARATION_FAILED}", task_id=key)
        else:
            await _keep_preparation(db, live, original)
        return {"help_card": None}
    if live.get("ci_event_id"):
        return {"help_card": None}
    source = f"входящее №{live['event_id']}" if live.get("event_id") is not None else f"запись office_pm {key}"
    step = (f"ТЗ по поручению {key} не подготовлено: {reason}. Проект: {live['project']}. Исходный текст: {source}. "
            f"Решить и записать итог: открыть карточку исполнителю с номером {key} либо отменить эту карточку "
            "с причиной в note, если работа не нужна. Не закрывайте её молча.")
    refs = [{"kind": "source", "ref": "office_pm:" + key}]
    if live.get("event_id") is not None:
        refs.append({"kind": "event", "ref": str(live["event_id"])})
    personal = await initial_mark(db, live["project"], card, refs)
    if live.get("notification_only"):
        if notify and not personal and not private_project(live["project"]):
            await _unassigned_failure_notice(db, live, reason)
        return {"help_card": None}
    if private_project(live["project"]) and not personal:
        return None  # a protected project must not create an escalation in the shared scope
    owner = (next((p for p in pm_engine.PRIVATE_RECIPIENTS if private_recipient(p, None)), None)
             if personal else selection.PM)
    if owner is None:
        return None
    try:
        async with db.begin_nested():
            item, created = await open_in_session(db, room=office_room(), task_id=card, agent="office_dashboard",
                title=f"Нужна помощь: ТЗ не готово · {key}", project=live["project"],
                priority=live.get("priority", 2), auto_pickup=not personal, responsible=owner,
                waiting_reason=ASSIGNED if personal else None, next_action=step, refs=refs)
            if item.get("personal") is not personal or (not created and refs[0] not in (item.get("refs") or [])):
                raise ValueError("preparation help scope or source changed")
    except Exception as exc:  # the stop itself is already saved
        log.warning("Help card for %s was not opened: %s", key, type(exc).__name__)
        item, created = None, False
    if personal and created:
        await _failure_notice(db, key, "Подготовка ТЗ остановлена. Следующий шаг указан в карточке.", task_id=card)
    elif notify and not personal:
        await _unassigned_failure_notice(db, live, reason)
    return {"help_card": card, "owner": owner, "next_step": step} if item is not None else None


async def close(key: str, reason: str) -> None:
    """The owner stopped the preparation on purpose: a decision, not a failure. Nobody has to be told or to act.

    The record leaves the list of preparations with its reason. The assignment stays in the document."""
    live = await st.require(KIND, key)
    if live["state"] not in (*ACTIVE, FAILED):
        return
    await st.put(KIND, key, dict(live, state=CLOSED, reason=reason))
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False, reason=f"ТЗ не готовилось. {reason}"))


async def escalate_failed() -> None:
    """Every stopped record gets its owner once: those stopped before the rule, and those whose card did not open."""
    for row in await st.rows(KIND, states=(FAILED,)):
        if "help_card" in row:
            continue
        try:
            await _hand_on(row)
        except Exception as exc:  # one record must not hold the others
            log.warning("Stopped brief %s was not handed on: %s", row["id"], type(exc).__name__)


async def _hand_on(row: Row) -> None:
    from dashboard.console.pm_brief_role import stopped_after_empty_briefs

    if row.get("reason") == STOPPED:  # only the engine stop has no error text of its own
        await close(row["id"], STOPPED_REASON)
        return
    async with st.atomic(), st._use() as db:
        live = await st.require(KIND, row["id"])
        if live["state"] != FAILED or "help_card" in live:
            return
        if "room_event_id" in live:
            await st.put(KIND, live["id"], dict(live, help_card=None))
            return  # the original Room card and its prior notices already own the failure
        if "notification_only" not in live and await stopped_after_empty_briefs(live):
            await st.put(KIND, live["id"], dict(live, notification_only=True, help_card=None))
            return
        if extra := await _escalate(db, live, live["reason"]):
            await st.put(KIND, live["id"], dict(live, **extra))


async def show_reason(live: dict) -> None:
    """The receipts of the assignment repeat the reason of its brief."""
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == live["id"]:
            await st.put(repo.RECEIPT, source, dict(receipt, reason=live["reason"]))


async def tell_quota(live: dict) -> None:
    """The brief waits for the subscription quota: Duet and DOT hear it once per assignment."""
    await st.put(KIND, live["id"], dict(live, quota_told=True))
    async with st._use() as db:
        for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
            await add_message(
                db, room=office_room(), from_agent=pm_engine.PM, to_agent=principal, status="info",
                message_id=f"pm-brief-quota-{live['id']}-{principal}",
                body=(f"{name}, подготовка ТЗ {live['id']}. {live['reason']}. Проект: {live['project']}. "
                      "Продолжится сама, повторять поручение не нужно."))


_DEVICE = "В поручении названо устройство. Нужна своя сессия проекта, общему пулу карточка не выдаётся."


def waiting_reason(row: dict, lacking: Counter | None = None) -> str:
    reason = pm_lease_refusal.waiting(private_project(row["project"]))
    if row.get("models"):
        reason = selection.waiting_for(row["models"], lacking) + " " + reason
    if common_pool.device_closed(row["project"], row["title"], row["goal"]):
        reason += " " + _DEVICE
    text = row["title"] + " " + row["goal"]
    if not private_project(row["project"]) and (needs := fitness.text_needs(text, fitness.direct_role(text))):
        reason += f" {needs}"
    return reason
