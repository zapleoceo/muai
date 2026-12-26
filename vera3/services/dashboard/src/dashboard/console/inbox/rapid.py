"""First decision from the accepted event, without waiting for brain-triage."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import attempts, business
from vera_shared.inbox.answer_intent import NO_TASK_REASON, is_no_task_answer
from vera_shared.inbox.clarification import learn_answer, owner_answer, read_answer
from vera_shared.inbox.routing import MODEL_OUTAGE, OUTAGES
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.inbox.wake import MEDIA, TRIAGE
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import keep_request
from vera_shared.room import task_open
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import validate_open_fields
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import (
    ci,
    delivery,
    dispatch,
    doubts,
    handover,
    history_scope,
    jobs,
    limits,
    mark_read,
    markers,
    own_grant,
    own_login,
    payments,
    project_sources,
    repo,
    reread,
    revisits,
    security,
    selection,
    store,
    unapplied,
)
from dashboard.console.inbox import (
    routing_gate as gate,
)
from dashboard.console.inbox.policy import (
    NAMES,
    VERANDA_REASON,
    Row,
    channel,
    signals,
    skip_outcome,
    veranda_mail,
)
from dashboard.console.inbox.triage_mode import unified
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
MODEL_SECONDS = 6.0
ANSWER_ATTEMPTS = 3
WAITING_TEXT = ("pending", "processing", "media_pending")
# The media worker always ends with a text or a refusal and wakes the job. This check covers a lost wake-up.
MEDIA_CHECK = timedelta(minutes=5)
DecisionAgent = Callable[[Row, float], Awaitable[Row]]


@dataclass(frozen=True)
class DispatcherReceipt:
    item_id: int
    room_status: str | None
    task_id: str | None = None


async def _routing() -> Row:
    rules = load_rules()
    async with get_session() as db:
        tasks = await db.scalars(
            select(Task)
            .where(
                Task.room == office_room(), Task.updated_at >= utc_naive_now() - timedelta(days=7)
            )
            .order_by(Task.updated_at.desc())
            .limit(60)
        )
        recent = [
            {
                "project": task.project,
                "state": task.status,
                "executor": task.responsible if task.responsible in delivery.PRINCIPALS else None,
            }
            for task in tasks
            if area_of(task, rules) == "personal"
        ][:15]
        # Only an authenticated registration is evidence of a declared model.
        # Do not infer a served version from the session or runtime.
        registrations = await db.execute(
            select(
                Instance.label,
                Instance.principal,
                Instance.client_info["executor_model"].as_string(),
            )
            .where(
                Instance.last_seen_at >= utc_naive_now() - timedelta(minutes=15),
                Instance.label.in_(delivery.PRINCIPALS),
            )
            .order_by(Instance.last_seen_at)
            .limit(60)
        )
        configured = {
            label: model
            for label, principal, model in registrations
            if model
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,79}", model)
            and delivery.PRINCIPALS.get(label) == principal
        }
    return {"recent": recent, "profiles": selection.SPECIALTIES, "configured_model": configured}


async def _ci(row: Row) -> Row:
    """The mail intake confirms a CI failure. Until then the job is only checked again."""
    found = await ci.ci_result(row)
    if found["decision"] == "pending":
        return {"route": "specialist", "reaction": "ci"}
    return {"route": "memory", "reaction": "ci", "_settled": found}


def _textless(row: Row) -> Row | None:
    """Wait while the media is being read. What stays empty and carries no signal needs nobody."""
    if row.get("status") in WAITING_TEXT:
        return {"route": "specialist", "reaction": MEDIA}
    if (row.get("status") == "done" and not signals(row) and not row.get("owner_answer")
            and (row.get("triage") or {}).get("needs_action") is not True):
        return {"route": "memory", "reaction": MEDIA}
    return None


def _triaged_meanwhile(row: Row, result: Row, status: str) -> bool:
    """The triage ended during this pass, when its wake-up found nothing to wake."""
    return result.get("reaction") == TRIAGE and row.get("status") in ("pending", "processing") and status == "done"


async def _reaction(row: Row, budget: float, agent: DecisionAgent | None = None) -> Row:
    if veranda_mail(row):
        return {"route": "memory", "save": True, "project": "veranda", "project_rule": "veranda_mail"}
    if markers.own_service_notice(row):
        return {"route": "memory", "reaction": "notice"}
    if project_sources.is_veranda_sepay(row):
        return {"route": "memory", "save": True, "project": "veranda", "project_rule": "veranda_sepay"}
    if row["source"] == "voice_command" and await repo.voice_owned(row["id"]):
        # Своя карточка и вопрос у голосовой очереди: второй вопрос о том же событии не нужен.
        return {"route": "memory", "save": True}
    if key := (await repo.existing([row["id"]])).get(row["id"]):
        return {"route": "linked", "linked": key}
    if not row.get("owner_answer") and (reason := await own_login.known(row) or await own_grant.known(row)):
        return {"route": "memory", "reaction": "notice", "save": True,
                "_settled": {"decision": "memory", "reason": reason}}
    if ci.ci_notice(row):
        return await _ci(row) if unified() else {"route": "specialist", "reaction": "ci"}
    if (not unified() and not row.get("owner_answer") and not row.get("_no_handler")
            and payments.payment_notice(row)):
        meta = row.get("meta") or {}
        if meta.get("is_channel") is True and meta.get("is_group") is False:
            explicit = await gate.prepare(row)
            if explicit and explicit.get("reaction") == "no_action":
                return explicit
        return {"route": "specialist", "reaction": "payment_notice"}
    meta = row["meta"] or {}
    if (
        meta.get("notification") is True
        or meta.get("summary") is True
        or meta.get("kind") in ("notification", "digest", "summary")
    ):
        return {"route": "memory", "reaction": "notice"}
    # The text holds only a placeholder or a caption until the recognition ends.
    if unified() and row.get("status") == "media_pending":
        return {"route": "specialist", "reaction": MEDIA}
    if not (row.get("content") or "").strip():
        if not unified():
            return {"route": "specialist", "reaction": "media"}
        if waiting := _textless(row):
            return waiting
    if row["project"] == "news" and not signals(row):
        return {"route": "noise", "reaction": "news"}
    if decision := await gate.prepare(row):
        choice = row.get("_project_choice")
        if not (unified() and agent is not None and decision.get("review") and choice and choice.question):
            return decision
        # An unknown project alone is not a question to the owner. The input is still read and judged.
        row["_unplaced"] = True
    if budget <= 0:
        raise TimeoutError
    if agent is not None:
        return await agent(row, budget)
    packet = await dispatch.decide([row], budget=budget, routing=await _routing())
    item = packet[row["id"]]
    return {
        key: item[key]
        for key in ("route", "linked", "importance", "save", "executor", "question", "brief",
                    "review", "project", "policy", "evidence", "owner_decision", "owner_context", "confidence", "outcome",
                    "own", "dispatcher_reaction")
        if key in item
    }


async def _prepare(row: Row, result: Row) -> None:
    await gate.stamped(row, result)
    if result.get("_dispatcher", {}).get("reaction") == "to_finance":
        result["route"] = "to_finance"
    if result["route"] not in dispatch.ROLES or result["route"] == "tech":
        return
    goal = (row.get("content") or "")[:1000]
    declared = result.get("project")
    project = (selection.PROJECTS.get(declared, declared) if declared
               else selection.project_for(row["project"], goal))
    if gate.private_project(project):
        result.update(target=delivery.SERVER_DISPATCHER)
        return
    target, _, _ = await selection.select_executor(
        project, result["route"], goal, result.get("executor", "acer")
    )
    result.update(target=target)


def _finance(result: Row) -> bool:
    # A payment stays with its handler even after a "no task" answer.
    return (result.get("reaction") in ("finance", "payment_notice")
            or (result.get("_dispatcher") or {}).get("reaction") == "to_finance")


def _corresponds(task: Task, ident: int) -> bool:
    return area_of(task, load_rules()) == "personal" and any(
        ref.get("kind") == "event" and ref.get("ref") == str(ident) for ref in task.refs
    )


async def _card(db: AsyncSession, row: Row, result: Row) -> str | None:
    ident = row["id"]
    room = office_room()
    if result.get("linked"):
        prior = await db.get(Task, (room, result["linked"]), with_for_update=True)
        if prior is None and await gate.defer_pm_link(result["linked"], ident):
            result["pm_preparing"] = True
            return result["linked"]
        if (
            prior
            and area_of(prior, load_rules()) == "personal"
            and prior.status in LIVE_STATUSES
        ):
            if _corresponds(prior, ident):
                return prior.task_id
            if await gate.current(db, row, result) and await gate.notify(db, prior, ident):
                return prior.task_id
            return None
        if result["route"] == "linked":
            return None
    key = f"vera-inbox-{ident}"
    existing = await db.get(Task, (room, key), with_for_update=True)
    if existing:
        if _corresponds(existing, ident):
            return key
        raise ValueError("inbox task id conflict")
    role = dispatch.ROLES[result["route"]]
    project = selection.PROJECTS.get(result["project"], result["project"])
    priority = 1 if result["importance"] >= 70 else 2
    goal = dispatch.context.goal(result.get("brief"))
    if prepared := await gate.pm_task(ident, project, result["route"], goal or f"Проверить запрос №{ident}",
                                       priority, owner_answer(row),
                                       trusted=gate.by_owner(row)):
        from dashboard.console import office_pm
        result["pm_preparing"] = await office_pm.preparing(prepared)
        return prepared
    if await gate.server_pickup(db, project):
        result["target"] = delivery.SERVER_DISPATCHER
    title = f"{role} · {NAMES[channel(row['source'])]} · №{ident}"
    spec: Row = {
        "depends_on": None,
        "next_action": dispatch.context.work_step(ident, role, goal, owner=gate.by_owner(row))
                       + dispatch.context.remarks(row, result),
        "project": project,
        "priority": priority,
        "responsible": result["target"],
        "auto_pickup": True,
        "refs": [{"kind": "event", "ref": str(ident)}],
    }
    # Rolling upgrade. The public open_task wrapper starts a separate transaction.
    opener = getattr(task_open, "open_in_session", None)
    if opener is not None:
        _, created = await opener(
            db,
            room=room,
            task_id=key,
            agent="office_dashboard",
            title=title,
            require_assignment=True,
            **spec,
        )
        task = await db.get(Task, (room, key), with_for_update=True)
        if not task:
            raise RuntimeError("missing inbox task")
        if not created:
            if _corresponds(task, ident):
                return key
            raise ValueError("inbox task id conflict")
    else:
        task = Task(
            room=room,
            task_id=key,
            created_by="office_dashboard",
            title=title,
            **validate_open_fields(key, **spec),
        )
        db.add(task)
        await record_event(
            db,
            room=room,
            task_id=key,
            kind="created",
            agent="office_dashboard",
            source_kind="service",
            text=title,
        )
    await keep_request(db, room, key, ident)
    if task.responsible != delivery.SERVER_DISPATCHER:
        task.next_checkpoint_at = utc_naive_now() + delivery.ACK
        await delivery.issue(db, task, 0)
        result["_issued"] = utc_naive_now()
    return key


async def _commit(ticket: Row, row: Row, result: Row, *, target_ms: int = DECISION_SLA_MS) -> DispatcherReceipt | None:
    ident = row["id"]
    async with st.atomic(), st._use() as db:
        job = await jobs.held(db, jobs.INPUT, ticket)
        if not job:
            return None
        if ticket.get("tail") and (history_scope.protected_facts(result)
                                   or await history_scope.excluded(db, [ident], lock=True)):
            jobs.finish(job, "manual", manual_review=True)
            return None
        previous = await st.find(repo.RECEIPT, str(ident))
        settling = not result and row.get("_skip") and previous and previous["decision"] == "pending"
        if previous and not jobs.resume_pending(previous, ticket) and not settling:
            jobs.finish_input(job, "specialist" if previous["decision"] == "pending" else "existing")
            return None
        if not result:
            if skip := row.get("_skip"):
                await jobs.settle(ident, skip)
            jobs.finish(job, "excluded")
            return None
        fresh = await db.get(EventRow, ident, with_for_update=True)
        rules = load_rules()
        # The first triage called it work during this pass. A guess known before was already judged by the model.
        work_project = bool(fresh) and rules.is_work_project(fresh.project) and not rules.is_work_project(row["project"])
        if work_project and (handover.is_alarm(result) or handover.is_urgent(row, result)):
            work_project = False
            result.update(route="work", project="itstep", review=False, question=None, linked=None, own=False)
        if not fresh or fresh.triage_status == "hidden" or work_project:
            await jobs.settle(ident, ("work", "IT STEP · рабочие поручения ведутся в Jira") if work_project
                              else ("memory", "Источник скрыт или недоступен · без разбора"))
            jobs.finish(job, "excluded")
            return None
        # The locked event: a repeated triage may have found a request after the model was asked.
        latest = {**row, "triage": fresh.triage_metadata, "status": fresh.triage_status, "nature": fresh.nature,
                  "importance": fresh.importance, "meta": fresh.metadata_ or {}, "content": fresh.content_text}
        if result["route"] == "to_finance" and not result.get("review"):
            await business.keep_in_project(db, latest, result)
        result = doubts.recheck_quiet(result, latest)
        route = "ask" if result.get("review") else result["route"]
        task = None
        level = result.get("importance")
        result["importance"] = (
            level if type(level) is int and 0 <= level <= 100 else row["importance"] or 0
        )
        one = unified()
        settled = result.get("_settled")
        public_advisory = (not settled and route not in ("work", "linked", "to_finance")
                           and handover.public_news_alarm(row, result))
        if public_advisory:
            # A broadcast classified as news by the first triage is not an alert about the owner.
            route = "memory"
            result.update(route=route, review=False, question=None, dispatcher_reaction="no_action",
                          outcome="Общее предупреждение из канала, действий владельца не требуется")
        check = result.get("own") or route in (*dispatch.ROLES, "to_finance") or (route == "linked" and row.get("_project_choice"))
        check = check or result.get("project_rule") == business.RULE
        if route == "to_finance" and row.get("_unplaced"):
            check = False  # Finance finds the project of a payment itself.
        outdated = False
        if check and not await gate.current(db, row, result):
            outdated = await gate.changed(db, row)
            if result.get("project_rule") == business.RULE:
                result.pop("project_rule")
            if one and outdated:
                result.update(review=False, reaction=TRIAGE, _dispatcher=None)
                route = "fallback"
            else:
                result.update(review=True, question="Изменились правила или проект. Как поступить с входящим?")
                route = "ask"
        if result.get("project") in {"itstep", "sinos"} and route in (*dispatch.ROLES, "linked", "to_finance"):
            route = "work"
        hand = (await handover.outcome(db, ticket, row, result, route)
                if one and not settled and not (route == "ask" and gate.routine(row)) else None)
        if hand:
            task = await handover.open_card(db, row, result, hand)
            decision, reason, route = "action", handover.reason(hand), "ops"
            result["review"] = False
        elif settled:
            decision, reason, task = settled["decision"], settled["reason"], settled.get("task_id")
        elif route == "to_finance":
            decision, reason = "memory", "Передано Финансисту"
            result["reaction"] = "finance"
        elif route in dispatch.ROLES or route == "linked":
            task = await _card(db, row, result)
            decision = "action" if task else "pending"
            reason = "Проверка в Офисе" if task else "Проверить связь с карточкой"
        elif route in dispatch.SKIP:
            decision, reason = route, dispatch.SKIP[route]
            if result.get("outcome"):
                reason = "Агент: " + result["outcome"]
            if result.get("reaction") == "owner_memory":
                if project := await learn_answer(db, ident, row):
                    result["project"] = project
                helper = row.get("answer_agent")
                reason = f"По ответу {'агента ' + helper if helper else 'владельца'} направлено в память."
        else:
            decision, reason = "pending", "Передано профильному обработчику"
        if result.get("project_rule") == "veranda_sepay":
            fresh.project = "veranda"
            reason = "Гостевая оплата Veranda сохранена"
        elif result.get("project_rule") == "veranda_mail":
            fresh.project = "veranda"
            reason = reason if hand else VERANDA_REASON
        elif result.get("project_rule") == business.RULE and not hand:
            fresh.project = result["project"]
            reason = business.REASON
        extra = {k: result[k] for k in ("policy", "evidence", "pm_preparing", "low_confidence") if k in result}
        if public_advisory:
            extra.update(dispatcher_reaction="no_action", public_advisory=True)
        if settled:
            extra.update({k: settled[k] for k in ("ci_key", "task_ids") if k in settled})
        if hand:
            extra.update(handover.marks(hand))
        if result.get("pm_preparing"):
            reason = "Готовится ТЗ PM"
        said, commanded = result.get("_dispatcher") or {}, dispatch.context.commanded(row, result)
        extra.update({key: True for key, on in (("urgent", handover.is_urgent(row, result)),
                                                ("agent_instruction", commanded)) if on})
        # A draft of the answer stays clean, it is sent as it is.
        if commanded and decision in dispatch.SKIP and route != "ask" and said["reaction"] != "reply_needed":
            reason += ". " + dispatch.context.INSTRUCTION
        if route == "memory" and result.get("dispatcher_reaction") == "reply_needed":
            extra["dispatcher_reaction"] = "reply_needed"
        if route == "to_finance":
            extra.update(dispatcher_reaction="to_finance", summary=reason)
        if route == "ask" or result.get("review") or (route == "linked" and not task):
            decision = "memory"
            unlinked = (await handover.outcome(db, ticket, row, result, "ask")
                        if one and route == "linked" and not gate.routine(row) else None)
            if unlinked:
                # The named card is closed or belongs to another area. DOT and Duet decide where it goes.
                result["linked"] = None
                task = await handover.open_card(db, row, result, unlinked)
                decision, reason, route = "action", handover.reason(unlinked), "ops"
                extra.update(handover.marks(unlinked))
            elif gate.routine(row):
                reason = "Рассылка без поручения"
                extra["dispatcher_reaction"] = "no_action"
            elif (route == "ask" and not _finance(result)
                  and is_no_task_answer(row.get("owner_answer"))):
                # The owner already said there is nothing to do. Another question or card would
                # only repeat it. Same path as owner_memory, the answer stays in its question row.
                if project := await learn_answer(db, ident, row):
                    result["project"] = project
                route, reason = "memory", NO_TASK_REASON
                extra.update(clarification=True, review=False, dispatcher_reaction="no_action")
            elif row.get("owner_answer"):
                choice = row.get("_project_choice")
                detail = ("проект пока не определён" if choice and choice.question
                          else "диспетчер уточняет маршрут")
                # A model outage or a rule change says nothing about the answer. Only an unusable answer
                # spends an attempt.
                by = (result.get("_dispatcher") or {}).get("by")
                outage = by in OUTAGES
                tried = job.body.get("answer_attempts", 0) + (not outage and not outdated)
                if outage or outdated:
                    cause = ("Модель временно недоступна" if by == MODEL_OUTAGE else
                             "Переписку не удалось прочитать" if outage else "Правила или проект изменились")
                    decision, reason = "pending", f"Ответ получен. {cause}, разбор повторится."
                    extra.update(clarification=True, review=False)
                elif tried < ANSWER_ATTEMPTS:
                    job.body = {**job.body, "answer_attempts": tried}
                    decision, reason = "pending", f"Ответ получен. Внутренняя проверка: {detail}."
                    extra.update(clarification=True, review=False)
                else:
                    job.body = {**job.body, "answer_attempts": tried}
                    extra.update(unapplied.unresolved(detail))
                    reason = extra["reason"]
            else:
                extra.update(await gate.question(db, row, result))
                reason = extra["reason"]
        elif decision == "pending" and row.get("owner_answer"):
            extra["clarification"] = True
            reason = "Ответ получен. Диспетчер повторит разбор."
        now = utc_naive_now()
        facts = {**jobs.receipt_time(fresh.received_at, now, target_ms), **jobs.first_clock(ticket, previous)}
        if "_issued" in result:
            facts["delivery_ms"] = jobs.elapsed(fresh.received_at, result["_issued"])
        audit = result.get("_dispatcher")
        if (audit and audit.get("reaction") == "needs_owner" and decision == "pending"
                and row.get("owner_answer")):
            # The model requested clarification again. Keep the attempt for audit,
            # but this event already has an answer and a scheduled internal retry.
            extra["dispatcher_reaction"] = None
        if audit and audit.get("confidence") is not None:
            extra["confidence"] = audit["confidence"]
        saved = await st.put(
            repo.RECEIPT,
            str(ident),
            {
                "decision": decision,
                "reason": reason,
                "task_id": task,
                **({"project": result["project"]} if result.get("project") else {}),
                **({"project_rule": result["project_rule"]} if result.get("project_rule") else {}),
                "reaction": result.get("reaction")
                if result.get("reaction")
                in (
                    "finance",
                    "ci",
                    "media",
                    "payment_notice",
                    "news",
                    "archive",
                    "notice",
                    TRIAGE,
                )
                else "assign" if route == "finance" else route,
                "importance": result["importance"],
                "save": result.get("save") is not False,
                "fallback": result.get("_failure"),
                **({"dispatcher_by": audit["by"], "dispatcher_reaction": audit["reaction"]} if audit else {}),
                **({"dispatcher_model_served": audit["served_model"]} if audit and audit.get("served_model") else {}),
                **({"security": result["security"]} if result.get("security") else {}),
                **facts,
                **extra,
            },
        )
        await store.confirm(db, ident, saved)
        if one and not ticket.get("second_pass"):
            await handover.announce(db, row, result, task)
        if audit:
            await attempts.record_batch(db, audit["item_id"], audit["attempts"])
        state = (
            ("fallback" if route == "fallback" else "specialist")
            if decision == "pending"
            else "decided"
        )
        if state == "specialist" and result.get("reaction") == MEDIA and row.get("status") == "media_pending":
            # The text may have arrived during this pass, when its wake-up found nothing to wake.
            wait = MEDIA_CHECK if fresh.triage_status == "media_pending" else timedelta(0)
            limits.wait_media(job, now, wait, task=task, **facts)
        elif decision == "pending" and _triaged_meanwhile(row, result, fresh.triage_status):
            jobs.finish(job, state, due=now, rechecks=job.body.get("rechecks", 0) + 1, task=task, **facts)
        else:
            job.body = {**job.body, **{key: result[key] for key in ("doubts", "triage_waits") if result.get(key)}}
            jobs.finish_input(job, state, task=task, **facts, **limits.crash(job, result.get("_failure")))
        if audit:
            return DispatcherReceipt(audit["item_id"], "ready" if task else None, task)
    return None


async def process_event(ticket: Row, *, agent: DecisionAgent | None = None,
                        target_s: float = DECISION_SLA_MS / 1000) -> DispatcherReceipt | None:
    ident = int(ticket["id"])
    if ticket.get("tail"):
        async with st.atomic(), st._use() as db:
            item = await jobs.held(db, jobs.INPUT, ticket)
            if not item:
                return None
            if await history_scope.excluded(db, [ident]):
                jobs.finish(item, "manual", manual_review=True)
                return None
    fallback = agent is None
    if fallback and unified():
        from dashboard.console.inbox.pult_agent import pult_agent
        agent = pult_agent(ticket)
    rows = await repo.events(ident=ident)
    if skip := skip_outcome(rows[0] if rows else None, await repo.work_chats()):
        if ticket.get("revisit"):
            await revisits.finish(ticket, {})
        else:
            await _commit(ticket, {"id": ident, "_skip": skip}, {})
        return None
    row = rows[0]
    if ticket.get("revisit"):
        result = {}
        if await revisits.prepare(ticket, row):
            try:
                async with asyncio.timeout(target_s - 2):
                    result = await _reaction(row, target_s - 3, agent)
            except (TimeoutError, ValueError, LookupError):
                result = {}
        if ticket["revisit"].get("batch"):
            if result.get("route"):
                await _prepare(row, result)
            return await reread.complete(ticket, row, result, _commit)
        await revisits.finish(ticket, result)
        return None
    if ticket.get("clarification"):
        row.update(await read_answer(ident))
        await revisits.resume_answer(ticket)
    if await jobs.already_done(ticket, row):
        return None
    retrying = ticket.get("manual_retry") or ticket.get("tail") or ticket.get("clarification")
    if not retrying and row["at"] < utc_naive_now() - timedelta(days=7):
        archived = await gate.stamped(row, {"route": "memory", "reaction": "archive"})
        await _commit(ticket, row, archived,
                      target_ms=int(target_s * 1000))
        return None
    again = retrying or ticket.get("rechecks") or ticket.get("waited")
    if not again and (until := await own_grant.wait_until(row)):
        await jobs.give_back(ticket, due=until, waited=True)
        return None
    if ticket.get("manual_retry") or ticket.get("tail"):
        # The queued handler never reads pre-cutover inputs, so delegating to it would loop forever.
        boundary = (await st.find("inbox", "recovery") or {}).get("since")
        row["_no_handler"] = bool(boundary) and jobs.stamp(row["received_at"]) < boundary
    started = utc_naive_now()
    age = (started - row["received_at"]).total_seconds()
    if again or age >= target_s - 3:
        row["_renew_budget"] = True
        age = 0
    budget = target_s - 3 - age
    if fallback:
        budget = min(MODEL_SECONDS, budget)
    try:
        async with asyncio.timeout(max(1, budget + 1)):
            result = await _reaction(row, budget, agent)
            if unified():
                result = doubts.recheck(ticket, result, fallback=fallback)
    except Exception as exc:
        # The input was not judged at all, so it is judged again later, whatever it looks like.
        log.warning("inbox pass failed: %s", type(exc).__name__)
        result = {"route": "fallback", "reaction": TRIAGE, "_failure": type(exc).__name__}
    # Пометка тратит только остаток общего срока после разбора.
    left = target_s - age - (utc_naive_now() - started).total_seconds()
    if result.get("project_rule") != "veranda_sepay":
        login = own_login.notice(row) if handover.is_alarm(result) else None
        await security.annotate(row, result, budget=left - 0.5, login=login)
    await _prepare(row, result)
    receipt = await _commit(ticket, row, result, target_ms=int(target_s * 1000))
    mark_read.after_decision(ticket, row)
    return receipt
