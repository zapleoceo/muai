"""Owner-only Office event journal; never returns delivery payloads or raw email."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, func, select
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.llm.employee_roles import ROLES, role_for_tool
from vera_shared.llm.usage_receipts import billing_evidence
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.activity import LABELS
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.department.routing import EVENT as DEPARTMENT_EVENT

router = APIRouter(prefix="/console/api/office", dependencies=[Depends(session.require_console)])
WINDOWS = {"24h": 1, "7d": 7, "30d": 30, "60d": 60}
ACTIONS = {key: label for key, label in LABELS.items() if key != "metadata_updated"}
ACTIONS.update({
    "qa_required": "Нужна проверка ОТК", "qa_submitted": "Отправлено в ОТК",
    "qa_running": "ОТК начал проверку", "qa_fallback": "ОТК сменил маршрут",
    "qa_passed": "ОТК принял", "qa_rejected": "ОТК отклонил",
    "qa_deployed": "ОТК подтвердил выкладку",
})
_UNKNOWN = "Не зафиксировано"
_EXPLAIN = {
    "claimed": "В журнале есть подтверждённый захват задачи.",
    "offer_accepted": "Исполнитель подтвердил получение предложения.",
    "answered": "Ответ записан в карточке задачи.",
    "lease_expired": "Журнал зафиксировал истечение аренды.",
    "offer_expired": "Принятие предложения не зафиксировано до срока.",
    "run_unverified": "Фактический запуск не подтверждён.",
    "ci_failed": "Получен сигнал о неуспешных проверках CI.",
}
_FAILED = {"blocked", "ci_failed", "qa_rejected", "offer_expired", "run_unverified", "lease_expired"}
_FINAL = {"done", "cancelled", "qa_passed", "qa_deployed"}
_LIMIT = 120
_METER_LIMIT = 10_000
_TOKEN = re.compile(r"[\w./:+-]{1,96}")


def _label(value: object) -> str | None:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        return None
    if redact_view(value) != value or re.search(r"[a-fA-F0-9]{24}|\d{12}", value):
        return None
    return value


def _at(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat(timespec="microseconds")


def _ref(task: Task, personal: bool) -> dict | None:
    if not personal or not _label(task.task_id) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", task.task_id):
        return None
    return {"room": task.room, "task": task.task_id}


def _task_row(event, task, rules) -> dict:
    personal = area_of(task, rules) == PERSONAL
    ref = _ref(task, personal)
    return {
        "type": "task", "at": _at(event.at), "agent": _label(event.agent) or _UNKNOWN,
        "model": _label(event.served), "role": "ОТК" if event.kind.startswith("qa_") else None,
        "action": ACTIONS[event.kind],
        "subject": "Личная задача" if personal else "Рабочая задача",
        "reference": ref,
        "result": ("Проблема" if event.kind in _FAILED else
                   "Подтверждено" if event.kind in _FINAL else None),
        "reason": _EXPLAIN.get(event.kind),
        "answer": "Записан в карточке" if event.kind == "answered" and ref else None,
        "error": ACTIONS[event.kind] if event.kind in _FAILED else None,
    }


async def _task_events(db, room, start, now, agent, task):
    q = (
        select(Event.id, Event.at, Event.kind, Event.agent,
               Event.data["model_served"].as_string().label("served"), Task)
        .join(Task, and_(Task.room == Event.room, Task.task_id == Event.task_id))
        .options(load_only(Task.project, Task.refs, Task.paths))
        .where(Event.room == room, Event.at.between(start, now), Event.kind.in_(ACTIONS))
        .order_by(Event.at.desc(), Event.id.desc()).limit(_LIMIT + 1)
    )
    if agent:
        q = q.where(Event.agent.is_(None) if agent == "_" else Event.agent == agent)
    if task:
        q = q.where(Event.task_id == task)
    rules = load_rules()
    rows = []
    for x in await db.execute(q):
        card = x[-1]
        row = _task_row(x, card, rules)
        rows.append((x.id, row))
    return rows


async def _inbox_attempts(db, start, now, agent, task):
    if agent and agent != "_":
        return []  # model and broker are not the executor's identity
    q = (
        select(Attempt.item_id, Attempt.n, Attempt.at, Attempt.model, Attempt.outcome,
               Attempt.error_kind, Inbox.source_kind, Inbox.source_ref)
        .join(Inbox, Inbox.id == Attempt.item_id)
        .where(Attempt.at.between(start, now))
        .order_by(Attempt.at.desc(), Attempt.item_id.desc(), Attempt.n.desc()).limit(_LIMIT + 1)
    )
    if task:
        q = q.where(Inbox.task_id == task)
    results = []
    for x in await db.execute(q):
        ref = x.source_ref if x.source_kind == "event" and re.fullmatch(r"[1-9]\d{0,18}", x.source_ref) else None
        results.append((x.item_id, {
            "type": "inbox", "at": _at(x.at), "agent": _UNKNOWN,
            "model": _label(x.model), "role": "Разбор входящего",
            "action": "Попытка разбора", "subject": "Входящее",
            "reference": {"inbox": ref} if ref else None, "result": _label(x.outcome),
            "reason": "Записана попытка обработки. Это не подтверждает закрытие входящего.",
            "answer": None, "error": _label(x.error_kind),
        }))
    return results


async def _next_events(db, room, rows, now):
    # Nearest next recorded task actions; not guesses based on its current status.
    chosen = [(event_id, row) for event_id, row in rows if row["type"] == "task" and row["reference"]]
    if not chosen:
        return
    keys = {r["reference"]["task"] for _, r in chosen}
    first = min(r["at"] for _, r in chosen)
    lo = datetime.fromisoformat(first).replace(tzinfo=None)
    q = (select(Event.id, Event.at, Event.task_id, Event.kind)
         .where(Event.room == room, Event.task_id.in_(keys), Event.kind.in_(ACTIONS),
                Event.at.between(lo, now))
         .order_by(Event.at, Event.id).limit(_METER_LIMIT + 1))
    events = (await db.execute(q)).all()
    by_task = defaultdict(list)
    for e in events[:_METER_LIMIT]:
        by_task[e.task_id].append((e.id, _at(e.at), ACTIONS[e.kind]))
    for event_id, row in chosen:
        row["following"] = [
            {"at": at, "action": action}
            for pk, at, action in by_task[row["reference"]["task"]]
            if (at, pk) > (row["at"], event_id)
        ][:3]
        row["following_limited"] = len(events) > _METER_LIMIT


async def _costs(db, start, now, agent, task):
    identity = Call.meter["agent"].as_string()
    q = (select(identity, Call.meter, Call.provider)
         .where(Call.created_at.between(start, now))
         .order_by(Call.created_at.desc(), Call.id.desc()).limit(_METER_LIMIT + 1))
    if agent:
        q = q.where(identity.is_(None) if agent == "_" else identity == agent)
    if task:
        q = q.where(Call.meter["task"].as_string() == task)
    raw = (await db.execute(q)).all()
    groups = {}
    for identifier, meter, provider in raw[:_METER_LIMIT]:
        source = _label(identifier)
        role = role_for_tool(source or "")
        label = ROLES[role][0] if role in ROLES else source or _UNKNOWN
        row = groups.setdefault(label, {"agent": label, "usd": 0.0, "priced": 0, "unknown": 0})
        _, price = billing_evidence(meter or {}, provider)
        if price is None:
            row["unknown"] += 1
        else:
            row["usd"] += price
            row["priced"] += 1
    return list(groups.values()), len(raw) > _METER_LIMIT


async def _unmatched(db, start, now):
    state = Item.body["state"].as_string()
    created = Item.body["created"].as_string()
    value = await db.scalar(select(func.count()).select_from(Item).where(
        Item.kind == DEPARTMENT_EVENT, state == "unmatched",
        created.between(start.replace(tzinfo=UTC).isoformat(), now.replace(tzinfo=UTC).isoformat())))
    return int(value or 0)


@router.get("/journal")
async def office_journal(
    period: Literal["24h", "7d", "30d", "60d"] = "7d",
    agent: Annotated[str, Query(max_length=96)] = "",
    task: Annotated[str, Query(max_length=96)] = "",
) -> dict:
    """Join bounded recorded actions under the owner's existing console session."""
    now = utc_naive_now()
    start = now - timedelta(days=WINDOWS[period])
    if (agent and not _label(agent)) or (task and not _label(task)):
        return {"items": [], "limited": False, "unmatched": None, "costs": [], "costs_limited": False}
    room = office_room()
    async with get_session() as db:
        tasks = await _task_events(db, room, start, now, agent, task)
        attempts = await _inbox_attempts(db, start, now, agent, task)
        combined = sorted(tasks + attempts, key=lambda e: (e[1]["at"], e[0]), reverse=True)
        await _next_events(db, room, combined[:_LIMIT], now)
        costs, costs_limited = await _costs(db, start, now, agent, task)
        unmatched = None if agent or task else await _unmatched(db, start, now)
    return {
        "items": [row for _, row in combined[:_LIMIT]], "limited": len(combined) > _LIMIT,
        "unmatched": unmatched, "costs": costs, "costs_limited": costs_limited,
    }
