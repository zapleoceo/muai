"""One durable pre-Room queue for Office development briefs."""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.llm.agent_registry import get_agent
from vera_shared.llm.broker_client import chat_async_via_broker
from vera_shared.llm.broker_errors import (
    BrokerJobErrored,
    BrokerJobGone,
    BrokerJobPending,
)
from vera_shared.llm.templates_dashboard import TEMPLATES
from vera_shared.office import common_pool, fitness, pm_engine, pm_models
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.full_brief import ACTION, WRITER, card_step
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import by_owner, keep_request
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_block, snooze_until
from vera_shared.room.personal import private_project
from vera_shared.room.task_events import record_event
from vera_shared.room.task_open import open_in_session
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import delivery_issue, repo, selection
from dashboard.console.pm_brief import InvalidBrief, brief, messages, old_pm_finishes
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

KIND = "office_pm"
CHOOSING = "ТЗ готово, ждёт исполнителя"
ISSUED = "ТЗ выдано"
ACTIVE = ("queued", "running", "retry")
ENDED = ("done", "failed", "cancelled")  # final states of an engine event
EXISTS = "Карточка уже есть"
UNPREPARED = "Исходное поручение в общем пуле, контекст уточнит исполнитель"
FAILED = "failed"  # the role gave up: the reason stays visible until the owner sends the assignment again


async def required(project: str, title: str, goal: str) -> bool:
    text = f"{title} {goal}".casefold()
    if re.search(r"\b(tech\b|development\b|bug\b|fix\b|implement|feature|разработ|доработ|реализ|"
                 r"исправ|сломал|почин|ошиб|дефект|сбой|баг|падает|зависает|добав|удал|внедр|"
                 r"не (работ|открыва|груз|хвата|отобража)|нет функц|отсутствует|код\b|депло|"
                 r"измен|передел|настро|интеграц|функционал|регресси|доработ|сломано|неисправ|"
                 r"нет (кноп|раздел|возможност)|remove|add\b|delete|broken|missing|error\b|crash)", text):
        return True
    if re.search(r"\b(сдела|созда|обнов|переписа|поменя|включ|выключ|вынес|убра|перенес)", text) and (
        re.search(r"\b(систем|код|пульт|виджет|кноп|форм[ауые]|раздел|интерфейс|функци|очеред|"
                  r"сервис|сайт|панел|приложен|экран|api|баз[ауые]|миграц|обработчик|агент)", text)
        or (project.casefold() in ("vera", "office", "aibroker", "snifferbot", "sim", "veranda")
            and fitness.direct_role(text) == "tech" and not re.search(r"отч[её]т|письм|встреч", text))
    ):
        return True
    return fitness.direct_role(text) == "tech" and not re.search(
        r"\b(провер|свер|оцен|узна|найти|выясн|отч[её]т|подтверд|напом|запрос|письм|соглас|"
        r"встреч|переписк|позвон|переда|плат[её]ж|ops\b|check\b)", text
    )


async def enqueue(*, task_id: str, project: str, title: str, goal: str, event_id: int | None = None,
                  priority: int | None = None, trusted: bool = False) -> str:
    """Join the source receipt transaction. A closed task allows a new explicit request."""
    digest = hashlib.sha256(repr((project.casefold(), " ".join(title.casefold().split()),
                                " ".join(goal.casefold().split()), trusted)).encode()).hexdigest()
    source = str(event_id) if event_id is not None else task_id
    async with st.atomic(), st._use() as db:
        if await st.find(KIND, task_id):
            return task_id
        index = await st.find("office_pm_goal", digest)
        if index and (other := await st.find(KIND, index["task_id"])):
            live = other["state"] in ACTIVE
            if not live:
                card = await db.get(Task, (office_room(), other["id"]))
                live = card and card.status in ("open", "blocked", "in_progress", "development")
            if live:
                if source not in other["sources"]:
                    other["sources"] = [*other["sources"], source]
                    await st.put(KIND, other["id"], other)
                return other["id"]
            if other["state"] == FAILED:
                await st.put(KIND, other["id"], dict(other, state="replaced"))
        await st.put(KIND, task_id, {"project": project, "title": title, "goal": goal, "event_id": event_id,
                     "trusted": trusted, "by_owner": trusted and by_owner(),
                     "priority": priority if priority is not None else 2,
                     "at": st.clock(), "attempts": 0, "sources": [source], "state": "queued", "reason": "Готовится ТЗ PM"})
        await st.put("office_pm_goal", digest, {"task_id": task_id, "at": st.clock()})
        return task_id


async def preparing(task_id: str) -> bool:
    return (await st.require(KIND, task_id))["state"] in ACTIVE


log = logging.getLogger(__name__)


async def _policy(project: str, db=None):
    from vera_shared.inbox.policy import load_policy
    return await load_policy(project, "pm", db)


async def _version() -> dict:
    entry = await get_agent("pm", runtime=True)
    return {"prompt_version": str(entry["version"]),
            "prompt_hash": hashlib.sha256((TEMPLATES["pm"] + "\n" + entry["prompt"]).encode()).hexdigest()}


async def related(db, row: dict) -> list[dict]:
    """Open cards of the project with the same title."""
    tasks = await db.execute(select(Task.task_id, Task.title).where(
        Task.room == office_room(), Task.project == row["project"], Task.status.in_(LIVE_STATUSES),
        Task.title == row["title"]).order_by(Task.task_id).limit(5))
    return [{"id": key, "title": redact_view(title)} for key, title in tasks]


async def _reserve(row: dict, policy: dict, version: dict) -> dict | None:
    # Snapshot the variable context and key before POST. Never reuse an ID under different rules.
    async with st.atomic(), st._use() as db:
        live = await _held(row)
        if not live or await already_issued(db, live):
            return None
        if ((not live.get("brief") or live.get("models")) and live.get("policy") == policy and all(live.get(k) == v for k, v in version.items())
                and (live.get("brief") or live.get("broker_key"))):
            return live
        context = await related(db, row)
        for field in ("complexity", "models", "qa_required", "decision_reason", "executor_model", "work_estimate"):
            live.pop(field, None)
        return await st.put(KIND, row["id"], dict(live, **version, policy=policy, brief=None, broker_job=None,
                            broker_key="office-pm-v3-" + uuid4().hex, broker_context=context))


async def _prepare(row: dict, prompt: str) -> dict:
    async def submitted(job_id: int | str, prompt_version: str) -> None:
        async with st.atomic():
            live = await _held(row)
            if (not live or live["broker_key"] != row["broker_key"] or live["prompt_version"] != prompt_version
                    or live.get("broker_job") not in (None, job_id)):
                raise ValueError("PM submission superseded")
            await st.put(KIND, row["id"], dict(live, broker_job=job_id))

    # A pre-deployment reservation can be retried after POST with no job ID.
    # Its idempotency key must still describe exactly the old request.
    system, user = messages(row, prompt, row["broker_context"],
                            rules_first=not row["broker_key"].startswith(("office-pm-v2-", "office-pm-v3-")),
                            include_work_estimate=row["broker_key"].startswith("office-pm-v3-"))
    answer, _ = await chat_async_via_broker(
        agent="pm",
        messages=[{**system, "content": TEMPLATES["pm"] + "\n" + system["content"]}, user],
        queue="agent.office.pm", require_queue=True, workflow="office.pm", poll_deadline_s=120,
        resume_job_id=row["broker_job"], resume_only=row["broker_job"] is not None, temperature=0.1,
        on_submitted=submitted, idempotency_key=row["broker_key"], expected_prompt_version=row["prompt_version"])
    try:
        return brief(row, answer)
    except (ValueError, TypeError) as exc:
        raise InvalidBrief from exc


def _after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def waits_quota(event: dict) -> bool:
    """The event only waits for the subscription quota, no request is in flight."""
    return event["state"] == "queued" and bool(event.get("waits"))


async def _engine_has(row: dict) -> bool:
    """An unfinished event of the engine owns the brief, whatever PM_ENGINE says in this process."""
    from dashboard.console.department import store

    event = await store.find(row["engine"]) if row.get("engine") else None
    if not event or event["state"] in ENDED:
        return False
    # Nothing is at the Broker during this wait, so a switched off engine does not keep the brief.
    return pm_engine.enabled() or not waits_quota(event)


async def _claim() -> dict | None:
    # The engine loads the console session and its secrets. The dispatcher only queues briefs and has neither.
    from dashboard.console.department import roles

    async with st.atomic():
        rows = [r for r in await st.rows(KIND, states=ACTIVE) if not await _engine_has(r)]
        if pm_engine.enabled() and pm_engine.PM in roles.ROLES:
            rows = [r for r in rows if old_pm_finishes(r)]
        now = st.clock()
        if any(r["state"] == "running" and r["until"] > now for r in rows):
            return None
        ready = (r for r in rows if r.get("until", "") <= now)
        row = min(ready, key=lambda r: (r["priority"], r["at"], r["id"]), default=None)
        if not row:
            return None
        row = await st.require(KIND, row["id"])  # locked: a new answer of the owner may have changed it since the list
        if row["state"] not in ACTIVE:
            return None
        row.pop("engine", None)  # a late step of the ended event no longer finds its brief
        row = await st.put(KIND, row["id"], dict(row, state="running", attempts=row["attempts"] + 1,
                                         until=_after(210), reason="PM проверяет контекст и ТЗ"))
        if row.get("quota_told"):
            await show_reason(row)
        return row


async def _held(row: dict) -> dict | None:
    live = await st.require(KIND, row["id"])
    if live["state"] == "running" and live["attempts"] == row["attempts"] and live["until"] > st.clock():
        return live
    return None


async def executor(db, live: dict, lacking: Counter | None = None) -> tuple[str, Any, dict | None] | None:
    """Who gets this brief now: the name, the route and the reason for the common pool.

    In a self-pickup project the card goes to the queue at once: no route, nobody to wait for.
    The brief's families and the needs of the request choose the session, the same as on every later hand-out.
    lacking collects what the live sessions miss, for the reason of the wait."""
    if is_self_pickup(live["project"]):
        return SERVER_DISPATCHER, None, None
    project, goal = live["project"], live["title"] + " " + live["goal"]
    pool = (None if common_pool.device_closed(project, live["title"], live["goal"])
            else common_pool.evidence(project, live["id"], private_project(project)))
    routes = await selection.pm_routes(db, utc_naive_now(), project, goal, common_pool=bool(pool),
                                       skip_task=live["id"], models=live.get("models") or (),
                                       lacking=lacking)
    target = next((name for name in routes if name != selection.PM), None)
    return (target, routes[target], pool if routes[target].pooled else None) if target else None


async def already_issued(db, live: dict) -> bool:
    """The card exists, so the assignment is issued. The card itself is not touched."""
    key = live["id"]
    if not (card := await db.get(Task, (office_room(), key))):
        return False
    if live.get("estimate_pending") and card.status in LIVE_STATUSES:
        now = utc_naive_now()
        if card.status != "open" or card.lease_holder or (await owner_block(db, card)).active:
            return True
        until = await snooze_until(db, card.room, key)
        return until is not None and until > now
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False, reason=EXISTS))
    await st.put(KIND, key, dict(live, state="ready", reason=EXISTS, responsible=card.responsible))
    return True


async def _prepare_estimate(db, live: dict, refs: list[dict], card: Task | None) -> None:
    key, room = live["id"], office_room()
    if card is None:
        _, created = await open_in_session(db, room=room, task_id=key, agent="office_dashboard",
            title=live["title"], project=live["project"], priority=live["priority"], auto_pickup=False,
            responsible=selection.PM, next_action=card_step(live["brief"]), refs=refs,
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
        estimate_pending=True, responsible=selection.PM, work_estimate=None, brief=None,
        broker_key=None, broker_job=None, broker_context=None, engine=None, until=_after(600),
        attempts=live.get("attempts", 0) + 1))


async def issue(db, live: dict, *, unprepared: bool = False) -> None:
    """Open the Room card with a ready brief. Joins the caller's `st.atomic()`.

    `unprepared`: preserve the incoming order while PM has no usable estimate."""
    if await already_issued(db, live):
        return
    key, room = live["id"], office_room()
    refs = [{"kind": "source", "ref": "office_pm:" + key}]
    if live["event_id"] is not None:
        refs.append({"kind": "event", "ref": str(live["event_id"])})
    pending = bool(live.get("estimate_pending"))
    previous = await db.get(Task, (room, key), with_for_update=True, populate_existing=True) if pending else None
    if previous and (previous.status != "open" or previous.lease_holder or previous.project != live["project"]):
        raise ValueError("preparation card changed before delivery")
    if (unprepared or pending or "work_estimate" in live) and not live.get("work_estimate"):
        await _prepare_estimate(db, live, refs, previous)
        return
    lacking: Counter = Counter()
    found = None if unprepared else await executor(db, live, lacking)
    target, route, pool = found or (SERVER_DISPATCHER, None, None)
    waiting = f"{CHOOSING}. {waiting_reason(live, lacking)}" if not found and not unprepared else None
    stage = UNPREPARED if unprepared else CHOOSING if waiting else ISSUED
    why = selection.route_reason(route) if route and live.get("models") else None
    if route and live.get("models") and route.below and live["trusted"]:
        live = dict(live, qa_required=True)  # a model below the brief is checked by QA, as the reason says
    live = dict(live, executor_model=route.model if route else None,
                executor_principal=route.principal if route else None, access_required=live["trusted"],
                executor_reason=why)
    step = card_step(live["brief"])
    if previous is not None:
        task = previous
        task.auto_pickup, task.responsible, task.next_action = True, target, step
        if task.waiting_reason == MISSING_ESTIMATE and task.waiting_until is None and not task.waiting_decision_owner:
            task.waiting_reason = None
        task.updated_at = utc_naive_now()
    else:
        _, created = await open_in_session(db, room=room, task_id=key, agent="office_dashboard",
            title=live["title"], project=live["project"], priority=live["priority"], auto_pickup=True,
            responsible=target, next_action=step, refs=refs)
        if not created:
            raise ValueError("room task id conflict")
        task = await db.get(Task, (room, key), with_for_update=True)
    if estimated := live.get("work_estimate"):
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=estimated["reason"],
                           data={"pm_work_estimate": estimated, "estimate_pending": False})
    if step != live["brief"]:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=live["brief"], data={"action": ACTION})
    if previous is None and live["event_id"] is not None:
        await keep_request(db, room, key, live["event_id"])
    if live["qa_required"]:
        await record_event(db, room=room, task_id=key, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", **{k: live[k] for k in (
                               "complexity", "models", "qa_required", "decision_reason", "executor_model")}})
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
                from dashboard.console.inbox.routing_gate import notify
                if not await notify(db, task, int(source)):
                    raise ValueError("PM fact does not match the task")
            label = "Прямое поручение" if live["trusted"] else "Просьба из входящих"
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False,
                                                    reason=UNPREPARED if unprepared else waiting or f"{label} · ТЗ готово"))
    await st.put(KIND, key, dict(live, state="ready", responsible=target, stage=stage, estimate_pending=False,
                                 reason=waiting or stage + (" · " + why if why else "")))


async def give_up(key: str, reason: str) -> None:
    """No brief: the preparation stops, shows why and tells Duet and DOT once. Joins the caller's `st.atomic()`.

    There is no Room card yet, so without the message the lost assignment is seen only in the console."""
    live = await st.require(KIND, key)
    if live["state"] not in ACTIVE:
        return
    await st.put(KIND, key, dict(live, state=FAILED, reason=reason))
    for source in live["sources"]:
        receipt = await st.find(repo.RECEIPT, source)
        if receipt and receipt.get("task_id") == key:
            await st.put(repo.RECEIPT, source, dict(receipt, pm_preparing=False, reason=f"ТЗ не готово. {reason}"))
    then = ("Поручение нужно повторить." if live["trusted"] else
            "Источник не доверенный, поэтому без ТЗ оно в общий пул не передаётся. "
            f"Если работа нужна, откройте карточку {key} сами.")
    async with st._use() as db:
        for principal, name in pm_engine.PRIVATE_RECIPIENTS.items():
            await add_message(
                db, room=office_room(), from_agent=pm_engine.PM, to_agent=principal, status="blocked",
                message_id=f"pm-brief-failed-{key}-{principal}",
                body=(f"{name}, подготовка ТЗ {key} остановлена, карточки в Room нет. Проект: {live['project']}. "
                      f"Причина: {reason}. {then}"))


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


async def _publish(row: dict) -> None:
    async with st.atomic(), st._use() as db:
        if live := await _held(row):
            await issue(db, live)


_DEVICE = "В поручении названо устройство. Нужна своя сессия проекта, общему пулу карточка не выдаётся."


def waiting_reason(row: dict, lacking: Counter | None = None) -> str:
    reason = pm_models.waiting(private_project(row["project"]))
    if row.get("models"):
        reason = selection.waiting_for(row["models"], lacking) + " " + reason
    if common_pool.device_closed(row["project"], row["title"], row["goal"]):
        reason += " " + _DEVICE
    text = row["title"] + " " + row["goal"]
    if not private_project(row["project"]) and (needs := fitness.text_needs(text, fitness.direct_role(text))):
        reason += f" {needs}"
    return reason


async def tick() -> bool:
    row = await _claim()
    if not row:
        return False
    reason = "Ожидаются правила проекта и PM"
    try:
        policy = await _policy(row["project"])
        if not policy.allowed:
            raise ValueError("unknown project")
        version = await _version()
        reserved = await _reserve(row, policy.receipt, version)
        if not reserved:
            return True
        row = reserved
        if not row.get("brief"):
            reason = "Ожидается полное ТЗ через подписку PM"
            ready = await _prepare(row, policy.prompt)
            current = await _policy(row["project"])
            if not current.allowed or current.receipt != policy.receipt or await _version() != version:
                raise ValueError("policy changed")
            async with st.atomic():
                if not (live := await _held(row)):
                    return True
                row = await st.put(KIND, row["id"], dict(live, **ready, broker_context=None))
        reason = "ТЗ готово, ожидается создание карточки в Room"
        current = await _policy(row["project"])
        if not current.allowed or current.receipt != policy.receipt or await _version() != version:
            raise ValueError("PM instructions changed before delivery")
        await _publish(row)
    except Exception as exc:  # noqa: BLE001 - keep a durable retry for broker, policy and delivery failures
        log.warning("PM %s retry: %s", row["id"], type(exc).__name__)
        async with st.atomic():
            if live := await _held(row):
                if isinstance(exc, (BrokerJobGone, BrokerJobErrored, InvalidBrief)):
                    live.update(broker_key=None, broker_job=None, broker_context=None)
                elif isinstance(exc, BrokerJobPending) and live.get("broker_job") is None:
                    live["broker_job"] = exc.job_id
                delay = min(600, 15 * 2 ** min(6, row["attempts"] - 1))
                await st.put(KIND, row["id"], dict(live, state="retry", reason=reason,
                                                   until=_after(delay)))
    return True


async def loop() -> None:
    while True:
        try:
            if await tick():
                await pause(0)
                continue
        except Exception:
            log.exception("Office PM worker unavailable")
        await pause(5)
