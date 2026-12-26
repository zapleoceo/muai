"""Shared guards for D1, quick processing, batch triage and manual task creation."""
from __future__ import annotations

import json
import re
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import read_answer, request_clarification
from vera_shared.inbox.wake import TRIAGE
from vera_shared.office import pm_access
from vera_shared.office.intake_common import office_room
from vera_shared.office.request_terms import from_owner
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.messages import add_message
from vera_shared.room.personal import private_project
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.console.inbox import markers
from dashboard.console.inbox.policy import (
    Row,
    linked_history,
    signals,
    visible,
    work_source,
)
from dashboard.console.inbox.triage_mode import unified
from dashboard.console.studio_team import state as st

_URGENT = re.compile(
    r"^\s*(?:(?:это|задача|это задача|сделай|надо|нужно)\s+)?"
    r"(?:срочн(?:о|ая)|экстренно|urgent)(?=$|[\s!:,.—-])", re.I)


async def server_pickup(db: AsyncSession, project: str) -> bool:
    """Leave the choice to the dispatcher: private cards go to Duet and DOT, a grant names who is asked first."""
    return private_project(project) or is_self_pickup(project) or await pm_access.configured(db, project)


def owner_priority(default: int | None, *instructions: str | None) -> int | None:
    """Only an explicit owner instruction may upgrade ordinary PM intake."""
    if default in (None, 1, 2) and any(_URGENT.match(value or "") for value in instructions):
        return 0
    return default


_REQUEST = re.compile(
    r"[?？]|\b(?:прошу|нужно|надо|срочно|должен|требуется|пожалуйста|сдела|проверь|проверить|"
    r"отправ|пришл|подготов|согласу|реши|напомни|исправ|оплат|перевед|срок|подтверд|"
    r"urgent|please|action required|deadline|can you|could you|due\b)", re.I)


def important(row: Row) -> bool:
    return bool((row.get("triage") or {}).get("needs_action") is True
                or row.get("nature") == "my_intent" or (row.get("importance") or 0) >= 70
                or row.get("source") in {"voice_command", "manual", "vera_chat"}
                or any(s.get("type") in {"task", "anomaly", "question"} for s in signals(row)))


def is_request(row: Row) -> bool:
    """The words ask for something: a question, a request or a term."""
    return bool(_REQUEST.search(f"{(row.get('meta') or {}).get('subject') or ''} {row.get('content') or ''}"))


def is_simple(row: Row) -> bool:
    """Triaged, unimportant, without a request, a task or a dated fact."""
    triage = row.get("triage") or {}
    return (row.get("status") == "done" and triage.get("needs_action") is False
            and not important(row) and (row.get("importance") or 0) < 50
            and all(s.get("type") in {"news", "offer", "event"} and not s.get("date") for s in signals(row))
            and not is_request(row))


def _delivery(row: Row, item: Row, text: str) -> Row:
    choice = row.get("_project_choice")
    if (item.get("route") != "ask" or item.get("owner_decision") is not True or item.get("review")
            or not choice or choice.question or not choice.project or choice.project != item.get("project")
            or item.get("linked") or item.get("same") or markers.own_bot(row)):
        return {}
    meta = row.get("meta") or {}
    identity = policy.source_identity(row.get("source") or "", row.get("account") or "", meta)
    if not identity:
        return {}
    key = (identity, meta.get("message_thread_id"), " ".join(re.findall(r"\w+", text.casefold())))
    return {"owner_context": item.get("owner_context"),
            "signal_group": sha256(json.dumps(key).encode()).hexdigest()}


def routine(row: Row) -> bool:
    choice = row.get("_project_choice")
    if row.get("owner_answer") or (choice and choice.reason == "project_conflict"):
        return False
    if choice and choice.reason == "unknown_project" and is_simple(row):
        return True
    meta = row.get("meta") or {}
    triage = row.get("triage") or {}
    return bool((meta.get("bulk") or meta.get("notification") or meta.get("summary") is True
                 or meta.get("kind") in ("notification", "digest", "summary")
                 or row.get("project") == "news" or row.get("nature") == "noise")
                and not (signals(row) or triage.get("needs_action") or row.get("nature") == "my_intent"))


async def prepare(row: Row, *, automatic: bool = True) -> Row | None:
    if (row.get("receipt") or {}).get("clarification") and not row.get("owner_answer"):
        row.update(await read_answer(row["id"]))
    choice = await policy.resolve_project(row)
    row["_project_choice"] = choice
    row["_policy"] = rules = await policy.load_policy(choice.project, "dispatcher")
    meta = row.get("meta") or {}
    if (automatic and rules.allowed and choice.project == "news" and choice.reason == "verified"
            and policy.SOURCE_KIND in choice.evidence and row.get("source") == "telegram"
            and meta.get("is_channel") is True and meta.get("is_group") is False
            and not row.get("owner_answer") and meta.get("author_role") != "self"
            and row.get("nature") != "my_intent" and not any(
                s.get("type") in {"anomaly", "security_alert"} for s in signals(row))):
        # A broadcast explicitly marked news by its owner is not an assignment.
        return {"route": "memory", "reaction": "no_action", "save": True, "review": False,
                "project": choice.project, "evidence": choice.evidence, "policy": rules.receipt,
                "reason": "Канал отмечен владельцем как источник новостей"}
    answer = row.get("owner_answer")
    if ((choice.reason == "unknown_project" or choice.project == "news") and isinstance(answer, str)
            and policy.memory_answer_scope(answer)):
        return {"route": "memory", "save": True, "reaction": "owner_memory"}
    if choice.question or not rules.allowed:
        if (choice.reason == "unknown_project" and row.get("status") in ("pending", "processing")
                and not row.get("owner_answer") and not important(row) and not routine(row)):
            return {"route": "specialist", "reaction": TRIAGE,
                    "reason": "Ждём признаки первичного разбора"}
        quiet = routine(row)
        return {"route": "memory", "save": True, "review": not quiet, "project": choice.project,
                "evidence": choice.evidence, "policy": rules.receipt,
                "question": choice.question or "К какому проекту относится входящее?",
                "reason": "Нет поручения по результату разбора" if quiet else "Нужно решение владельца"}
    return None


async def stamped(row: Row, result: Row) -> Row:
    if choice := row.get("_project_choice"):
        if not result.get("project"):
            result["project"] = choice.project
        result.setdefault("evidence", choice.evidence)
        result.setdefault("policy", row["_policy"].receipt)
    if not result.get("policy"):
        project = result.get("project") or row.get("project")
        rules = await policy.load_policy(project, "dispatcher")
        result.update(policy=rules.receipt, project=project)
    return result


async def _facts(db: AsyncSession, row: Row) -> tuple[policy.ProjectChoice, policy.Policy] | None:
    event = await db.get(EventRow, row["id"], with_for_update=True)
    if not event or event.triage_status == "hidden":
        return None
    fresh = {**row, "project": event.project, "meta": event.metadata_, "account": event.account,
             "source": event.source, "triage": event.triage_metadata, "content": (event.content_text or "")[:4000]}
    if not visible(fresh) or linked_history(fresh) or work_source(fresh, set()):
        return None
    choice = await policy.resolve_project(fresh, session=db)
    return choice, await policy.load_policy(choice.project, "dispatcher", session=db)


async def changed(db: AsyncSession, row: Row) -> bool:
    """The project or its rules moved on after this row was read, so the decision itself is outdated."""
    choice, rules = row.get("_project_choice"), row.get("_policy")
    facts = await _facts(db, row)
    return bool(facts and choice and rules
                and (facts[0].project != choice.project or facts[1].receipt != rules.receipt))


async def current(db: AsyncSession, row: Row, item: Row) -> bool:
    facts = await _facts(db, row)
    if not facts:
        return False
    choice, rules = facts
    return bool(not choice.question and rules.allowed and choice.project == item.get("project")
                and rules.receipt == item.get("policy"))


async def question(db: AsyncSession, row: Row, item: Row) -> Row:
    raw = item.get("question")
    text = (raw.strip()[:300] if isinstance(raw, str) else "") or "Как поступить с этим входящим?"
    result: Row = {"review": True, "dispatcher_reaction": "needs_owner",
                   "question": text, "reason": "Вопрос владельцу · " + text}
    if not row.get("owner_answer") and await request_clarification(
            db, row["id"], text, project=item.get("project"),
            required=unified(), owner_decision=item.get("owner_decision") is True, **_delivery(row, item, text)):
        result["clarification"] = True
    return result


async def notify(db: AsyncSession, task: RoomTaskRow, ident: int) -> bool:
    """Caller holds the task row. The receipt, signal and link commit together."""
    room, card = office_room(), task.task_id
    if await attestation_for(db, room, card):
        return False
    digest = sha256(f"{card}:{ident}".encode()).hexdigest()[:32]
    key = "inbox-fact-" + digest
    prior = await db.scalar(select(RoomMessageRow).where(
        RoomMessageRow.room == room, RoomMessageRow.message_id == key))
    if prior:
        return prior.task_id == card and prior.from_agent == "office_dashboard"
    await add_message(db, room=room, message_id=key, from_agent="office_dashboard", task_id=card,
                      status="info", body=f"Новый факт из входящих по этой карточке. "
                      f"Источник: https://my.zapleo.com/#event:{ident}")
    return True


def by_owner(row: Row) -> bool:
    return from_owner(row.get("source"), row.get("meta"))


async def pm_task(ident: int, project: str, role: str, goal: str, priority: int,
                  answer: str | None = None, *, trusted: bool = False) -> str | None:
    from dashboard.console import office_pm

    title = f"Проверка входящего №{ident}"
    if role != "tech" and not await office_pm.required(project, title, goal):
        return None
    return await office_pm.enqueue(task_id=f"vera-inbox-{ident}", project=project, title=title,
                                   goal=goal, event_id=ident, priority=owner_priority(priority, answer),
                                   trusted=trusted)


async def defer_pm_link(card: str, ident: int) -> bool:
    """A follow-up in the same batch can arrive before the PM publishes the task."""
    from dashboard.console import office_pm

    pending = await st.find(office_pm.KIND, card)
    if not pending or pending["state"] not in office_pm.ACTIVE:
        return False
    if str(ident) not in pending["sources"]:
        await st.put(office_pm.KIND, card, {**pending, "sources": [*pending["sources"], str(ident)]})
    return True
