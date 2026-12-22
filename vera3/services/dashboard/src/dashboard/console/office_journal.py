"""Owner-only Office event journal; never returns delivery payloads or raw email."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, and_, case, cast, or_, select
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
# Отправка людям от имени владельца: событие metadata_updated с data.send (office/outbound.py).
SENDS = {
    "prepared": "Отправка подготовлена", "checked": "Отправка проверена",
    "refused": "Отправка возвращена автору", "started": "Отправка начата",
    "sent": "Отправлено человеку", "failed": "Не отправлено",
    "unknown": "Исход отправки неизвестен",
}
_SEND_STEP = Event.data["send"]["step"].as_string()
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
    action = SENDS.get(event.send, _UNKNOWN) if event.send else ACTIONS[event.kind]
    failed = event.kind in _FAILED or event.send in ("failed", "unknown")
    return {
        "type": "task", "at": _at(event.at), "agent": _label(event.agent) or _UNKNOWN,
        "model": _label(event.served), "role": "ОТК" if event.kind.startswith("qa_") else None,
        "action": action,
        "subject": "Личная задача" if personal else "Рабочая задача",
        "reference": ref,
        "result": ("Проблема" if failed else
                   "Подтверждено" if event.kind in _FINAL or event.send == "sent" else None),
        # Короткое имя получателя без адреса и текста сообщения; рабочая карточка идёт без него.
        "reason": event.send_text if event.send and personal else _EXPLAIN.get(event.kind),
        "answer": "Записан в карточке" if event.kind == "answered" and ref else None,
        "error": action if failed else None,
    }


async def _task_events(db, room, start, now, agent, task):
    q = (
        select(Event.id, Event.at, Event.kind, Event.agent,
               Event.data["model_served"].as_string().label("served"), _SEND_STEP.label("send"),
               case((_SEND_STEP.is_not(None), Event.text)).label("send_text"), Task)
        .join(Task, and_(Task.room == Event.room, Task.task_id == Event.task_id))
        .options(load_only(Task.project, Task.refs, Task.paths))
        .where(Event.room == room, Event.at.between(start, now),
               or_(Event.kind.in_(ACTIONS), _SEND_STEP.is_not(None)))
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


def _source_allowed(card, ref):
    # Same stable event -> task provenance used by recovery, not a numeric id alone.
    return card.task_id == f"vera-inbox-{ref}" or any(
        isinstance(row, dict) and row.get("kind") == "event" and str(row.get("ref")) == ref
        for row in card.refs or []
    )


async def _inbox_attempts(db, room, start, now, agent, task):
    if agent and agent != "_":
        return [], False  # model and broker are not the executor's identity
    q = (
        select(Attempt.item_id, Attempt.n, Attempt.at, Attempt.model, Attempt.outcome,
               Attempt.error_kind, Inbox.source_ref, Task)
        .join(Inbox, Inbox.id == Attempt.item_id)
        .join(Task, and_(Task.room == room, Task.task_id == Inbox.task_id))
        .options(load_only(Task.project, Task.refs, Task.paths))
        .where(Attempt.at.between(start, now), Inbox.source_kind == "event")
        .order_by(Attempt.at.desc(), Attempt.item_id.desc(), Attempt.n.desc()).limit(_LIMIT + 1)
    )
    if task:
        q = q.where(Inbox.task_id == task)
    results, rules = [], load_rules()
    raw = (await db.execute(q)).all()
    for x in raw:
        card = x[-1]
        ref = x.source_ref
        if (not re.fullmatch(r"[1-9]\d{0,18}", ref) or int(ref) >= 2**63
                or not _ref(card, area_of(card, rules) == PERSONAL) or not _source_allowed(card, ref)):
            continue
        results.append((x.item_id, {
            "type": "inbox", "at": _at(x.at), "agent": _UNKNOWN,
            "model": _label(x.model), "role": "Разбор входящего",
            "action": "Попытка разбора", "subject": "Входящее",
            "reference": {"inbox": ref}, "result": _label(x.outcome),
            "reason": "Записана попытка обработки. Это не подтверждает закрытие входящего.",
            "answer": None, "error": _label(x.error_kind),
        }))
    return results, len(raw) > _LIMIT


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


async def _costs(db, room, start, now, agent, task):
    identity = Call.meter["agent"].as_string()
    task_key = Call.meter["task"].as_string()
    receipt_room = Call.meter["room"].as_string()
    scope = receipt_room == room
    if room == "main":
        # The Office runner writes unscoped receipts only for main.
        scope = or_(scope, and_(receipt_room.is_(None), Call.workflow == "office-run"))
    q = (select(identity, Call.meter, Call.provider, Task)
         .join(Task, and_(Task.room == room, Task.task_id == task_key))
         .options(load_only(Task.project, Task.refs, Task.paths))
         .where(scope, Call.created_at.between(start, now))
         .order_by(Call.created_at.desc(), Call.id.desc()).limit(_METER_LIMIT + 1))
    if agent:
        q = q.where(identity.is_(None) if agent == "_" else identity == agent)
    if task:
        q = q.where(task_key == task)
    raw = (await db.execute(q)).all()
    rules, groups = load_rules(), {}
    for identifier, meter, provider, card in raw[:_METER_LIMIT]:
        if not _ref(card, area_of(card, rules) == PERSONAL):
            continue
        source = _label(identifier)
        role = role_for_tool(source or "")
        label = source or _UNKNOWN
        row = groups.setdefault(label, {"agent": label, "role": ROLES[role][0] if role in ROLES else None,
                                        "usd": 0.0, "priced": 0, "unknown": 0})
        _, price = billing_evidence(meter or {}, provider)
        if price is None:
            row["unknown"] += 1
        else:
            row["usd"] += price
            row["priced"] += 1
    return list(groups.values()), len(raw) > _METER_LIMIT


async def _unmatched(db, room, start, now):
    # The department's Office listener records the append-only source event id
    # and trusted room/task payload. Other sources and unlinked rows belong elsewhere.
    payload = Item.body["data"]["payload"]
    q = (select(Task).join(Event, and_(Event.room == Task.room, Event.task_id == Task.task_id))
         .join(Item, Item.body["external_id"].as_string() == cast(Event.id, String))
         .options(load_only(Task.project, Task.refs, Task.paths))
         .where(Task.room == room, payload["room"].as_string() == room,
                payload["task_id"].as_string() == Task.task_id, Item.kind == DEPARTMENT_EVENT,
                Item.body["source"].as_string() == "office", Item.body["state"].as_string() == "unmatched",
                Item.body["created"].as_string().between(start.replace(tzinfo=UTC).isoformat(),
                                                         now.replace(tzinfo=UTC).isoformat()))
         .limit(_METER_LIMIT + 1))
    rows, rules = (await db.scalars(q)).all(), load_rules()
    if len(rows) > _METER_LIMIT:
        return None
    return sum(bool(_ref(card, area_of(card, rules) == PERSONAL)) for card in rows)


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
        attempts, attempts_limited = await _inbox_attempts(db, room, start, now, agent, task)
        combined = sorted(tasks + attempts, key=lambda e: (e[1]["at"], e[0]), reverse=True)
        await _next_events(db, room, combined[:_LIMIT], now)
        costs, costs_limited = await _costs(db, room, start, now, agent, task)
        unmatched = None if agent or task else await _unmatched(db, room, start, now)
    return {
        "items": [row for _, row in combined[:_LIMIT]], "limited": attempts_limited or len(combined) > _LIMIT,
        "unmatched": unmatched, "costs": costs, "costs_limited": costs_limited,
    }
