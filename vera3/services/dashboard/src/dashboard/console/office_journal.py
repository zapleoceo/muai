"""Owner-only Office event journal; never returns delivery payloads or raw email."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, and_, case, cast, or_, select, true
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.llm.employee_roles import ROLES, role_for_tool
from vera_shared.llm.usage_receipts import billing_evidence
from vera_shared.office.agent_names import agent_name
from vera_shared.office.intake_common import office_room
from vera_shared.office.name_book import known_names, name_key
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console import journal_timeline, session
from dashboard.console.activity import LABELS, activity_preview
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.journal_names import (
    card_matches,
    card_title,
    named_like,
)
from dashboard.console.journal_page import JournalKey, older_than, read_cursor

router = APIRouter(prefix="/console/api/office", dependencies=[Depends(session.require_console)])
WINDOWS = {"24h": 1, "7d": 7, "30d": 30, "60d": 60}
ACTIONS = {key: label for key, label in LABELS.items() if key != "metadata_updated"}
ACTIONS.update({
    "qa_required": "Задание на разработку", "qa_submitted": "Отправлено в ОТК",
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
_CARD_FIELDS = (Task.project, Task.refs, Task.paths)


def _found(text: str, words: str) -> bool:
    return text.casefold() in words.casefold()


def _by_action_or_agent(q: str, names: dict[str, str]):
    kinds = [kind for kind, label in ACTIONS.items() if _found(q, label)]
    steps = [step for step, label in SENDS.items() if _found(q, label)]
    return or_(Event.kind.in_(kinds), _SEND_STEP.in_(steps), named_like(names, q),
               Event.agent.icontains(q, autoescape=True))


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


def _task_status(kind: str, send: str | None) -> str:
    if kind in _FAILED or send in ("failed", "unknown"):
        return "problems"
    return "confirmed" if kind in _FINAL or send == "sent" else "actions"


def _task_row(event, task, rules, names) -> dict:
    personal = area_of(task, rules) == PERSONAL
    ref = _ref(task, personal)
    action = SENDS.get(event.send, _UNKNOWN) if event.send else ACTIONS[event.kind]
    status = _task_status(event.kind, event.send)
    return {
        "type": "task", "at": _at(event.at), "agent": _label(event.agent) or _UNKNOWN,
        "who": names.get(name_key(event.agent, event.session)) or agent_name(event.agent, event.session) if event.agent else None,
        "model": _label(event.served), "role": "ОТК" if event.kind.startswith("qa_") else None,
        "action": action,
        "subject": "Личная задача" if personal else "Рабочая задача", "title": card_title(task, rules),
        "reference": ref,
        "result": {"problems": "Проблема", "confirmed": "Подтверждено"}.get(status),
        # Короткое имя получателя без адреса и текста сообщения; рабочая карточка идёт без него.
        "reason": event.send_text if event.send and personal else _EXPLAIN.get(event.kind),
        "answer": "Записан в карточке" if event.kind == "answered" and ref else None,
        "error": action if status == "problems" else None,
    }


def _task_query(fields, room, start, now, agent, task, text, by_text, until=None):
    q = (
        select(*fields, by_text.label("by_text"), Task).select_from(Event)
        .join(Task, and_(Task.room == Event.room, Task.task_id == Event.task_id))
        .where(Event.room == room, Event.at.between(start, now),
               or_(Event.kind.in_(ACTIONS), and_(Event.kind == "metadata_updated", _SEND_STEP.is_not(None))))
    )
    if agent:
        q = q.where(Event.agent.is_(None) if agent == "_" else Event.agent == agent)
    if task:
        q = q.where(Event.task_id == task)
    if text:
        q = q.where(or_(by_text, card_matches(text)))
    return q.where(Event.at < until) if until is not None else q


async def _task_events(db, room, start, now, agent, task, *, text="", before=None, until=None):
    names = await known_names(db)
    by_text = _by_action_or_agent(text, names) if text else true()
    fields = (Event.id, Event.at, Event.kind, Event.agent, Event.session,
              Event.data["model_served"].as_string().label("served"), _SEND_STEP.label("send"),
              case((_SEND_STEP.is_not(None), Event.text)).label("send_text"))
    q = (_task_query(fields, room, start, now, agent, task, text, by_text, until)
         .options(load_only(Task.title, *_CARD_FIELDS))
         .where(older_than(before, Event.at, "task", (Event.id,)))
         .order_by(Event.at.desc(), Event.id.desc()).limit(_LIMIT + 1))
    rules = load_rules()
    rows = []
    reports = {}
    raw = (await db.execute(q)).all()
    for x in raw:
        row = _task_row(x, x[-1], rules, names)
        # Номер и название рабочей карточки скрыты: совпадение только по ним не показываем.
        if x.by_text or row["reference"]:
            rows.append((JournalKey(x.at, "task", x.id), row))
            if x.kind == "progress" and row["reference"]:
                reports[x.id] = row
    # Same preview as the desktop. Do not read work-card bodies or other event text.
    if reports:
        for ident, body in (await db.execute(select(Event.id, Event.text).where(Event.id.in_(reports)))).all():
            reports[ident]["reason"] = activity_preview(body)
    return rows, JournalKey(raw[-1].at, "task", raw[-1].id) if len(raw) > _LIMIT else None


def _source_allowed(card, ref):
    # Same stable event -> task provenance used by recovery, not a numeric id alone.
    return card.task_id == f"vera-inbox-{ref}" or any(
        isinstance(row, dict) and row.get("kind") == "event" and str(row.get("ref")) == ref
        for row in card.refs or []
    )


def _attempt_query(fields, room, start, now, task, text, until=None):
    q = (
        select(*fields, Inbox.source_ref, Task).select_from(Attempt)
        .join(Inbox, Inbox.id == Attempt.item_id)
        .join(Task, and_(Task.room == room, Task.task_id == Inbox.task_id))
        .where(Attempt.at.between(start, now), Inbox.source_kind == "event")
    )
    if task:
        q = q.where(Inbox.task_id == task)
    if text and not _found(text, "Попытка разбора") and not _found(text, "Входящее"):
        q = q.where(card_matches(text))
    return q.where(Attempt.at < until) if until is not None else q


def _visible_attempt(card, ref, rules) -> bool:
    return bool(re.fullmatch(r"[1-9]\d{0,18}", ref) and int(ref) < 2**63
                and _ref(card, area_of(card, rules) == PERSONAL) and _source_allowed(card, ref))


async def _inbox_attempts(db, room, start, now, agent, task, *, text="", before=None, until=None):
    if agent and agent != "_":
        return [], None  # model and broker are not the executor's identity
    fields = Attempt.item_id, Attempt.n, Attempt.at, Attempt.model, Attempt.outcome, Attempt.error_kind
    q = (_attempt_query(fields, room, start, now, task, text, until)
         .options(load_only(Task.title, *_CARD_FIELDS))
         .where(older_than(before, Attempt.at, "inbox", (Attempt.item_id, Attempt.n)))
         .order_by(Attempt.at.desc(), Attempt.item_id.desc(), Attempt.n.desc()).limit(_LIMIT + 1))
    results, rules = [], load_rules()
    raw = (await db.execute(q)).all()
    for x in raw:
        card = x[-1]
        ref = x.source_ref
        if not _visible_attempt(card, ref, rules):
            continue
        results.append((JournalKey(x.at, "inbox", x.item_id, x.n), {
            "type": "inbox", "at": _at(x.at), "agent": _UNKNOWN, "who": None,
            "model": _label(x.model), "role": "Разбор входящего",
            "action": "Попытка разбора", "subject": "Входящее", "title": card_title(card, rules),
            "reference": {"inbox": ref}, "result": _label(x.outcome),
            "reason": "Записана попытка обработки. Это не подтверждает закрытие входящего.",
            "answer": None, "error": _label(x.error_kind),
        }))
    last = raw[-1] if len(raw) > _LIMIT else None
    return results, JournalKey(last.at, "inbox", last.item_id, last.n) if last else None


async def _next_events(db, room, rows, now):
    # Nearest next recorded task actions; not guesses based on its current status.
    chosen = [(key.id, row) for key, row in rows if row["type"] == "task" and row["reference"]]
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
    payload = Run.data["payload"]
    q = (select(Task).join(Event, and_(Event.room == Task.room, Event.task_id == Task.task_id))
         .join(Run, Run.external_id == cast(Event.id, String))
         .options(load_only(Task.project, Task.refs, Task.paths))
         .where(Task.room == room, payload["room"].as_string() == room,
                payload["task_id"].as_string() == Task.task_id, Run.source == "office", Run.state == "unmatched",
                Run.created_at.between(start, now))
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
    q: Annotated[str, Query(max_length=96)] = "",
    before: Annotated[str, Query(max_length=96)] = "",
    summary: bool = True,
    from_at: datetime | None = None,
    until_at: datetime | None = None,
) -> dict:
    """Join bounded recorded actions under the owner's existing console session.

    `next` is the cursor of the following page: pass it back as `before`.
    """
    position, text = read_cursor(before), q.strip()
    now = utc_naive_now()
    start = now - timedelta(days=WINDOWS[period])
    until = None
    if from_at is not None or until_at is not None:
        if (not from_at or not until_at or from_at.utcoffset() is None or until_at.utcoffset() is None
                or from_at >= until_at):
            raise HTTPException(422, "Некорректный интервал журнала")
        start = max(start, from_at.astimezone(UTC).replace(tzinfo=None))
        until = until_at.astimezone(UTC).replace(tzinfo=None)
    if (agent and not _label(agent)) or (task and not _label(task)):
        return {"items": [], "limited": False, "unmatched": None, "costs": [], "costs_limited": False,
                "next": None}
    room = office_room()
    async with get_session() as db:
        tasks, tasks_end = await _task_events(db, room, start, now, agent, task, text=text, before=position, until=until)
        attempts, attempts_end = await _inbox_attempts(db, room, start, now, agent, task, text=text, before=position, until=until)
        # Ниже последней прочитанной строки обрезанной выборки порядок неизвестен: это следующая страница.
        end = max((key for key in (tasks_end, attempts_end) if key), default=None)
        combined = sorted((row for row in tasks + attempts if end is None or row[0] >= end),
                          key=lambda row: row[0], reverse=True)
        page = combined[:_LIMIT]
        following = page[-1][0] if len(combined) > _LIMIT else end
        await _next_events(db, room, page, now)
        costs, costs_limited = await _costs(db, room, start, now, agent, task) if summary else ([], False)
        unmatched = await _unmatched(db, room, start, now) if summary and not (agent or task) else None
    return {
        "items": [{**row, "key": key.token()} for key, row in page], "limited": following is not None,
        "unmatched": unmatched, "costs": costs, "costs_limited": costs_limited,
        "next": following.token() if following else None,
    }


@router.get("/journal/timeline")
async def timeline(
    period: journal_timeline.Period = "24h",
    tz: Annotated[str, Query(max_length=96)] = "UTC",
    q: Annotated[str, Query(max_length=96)] = "",
    agent: Annotated[str, Query(max_length=96)] = "",
    task: Annotated[str, Query(max_length=96)] = "",
) -> dict:
    now, room, text = utc_naive_now(), office_room(), q.strip()
    edges = journal_timeline.buckets(period, tz, now)
    buckets = journal_timeline.empty(edges)
    if (not agent or _label(agent)) and (not task or _label(task)):
        rules = load_rules()
        async with get_session() as db:
            by_text = _by_action_or_agent(text, await known_names(db)) if text else true()
            fields = (Event.at, Event.kind, _SEND_STEP)
            events = _task_query(fields, room, edges[0], now, agent, task, text, by_text)
            if text:
                events = events.options(load_only(*_CARD_FIELDS))
                async for at, kind, send, by_text, card in await db.stream(events.execution_options(yield_per=512)):
                    if by_text or _ref(card, area_of(card, rules) == PERSONAL):
                        journal_timeline.add(buckets, edges, at, _task_status(kind, send))
            else:  # без поиска видны все события, карточки читать незачем
                for at, kind, send in await db.execute(events.with_only_columns(*fields)):
                    journal_timeline.add(buckets, edges, at, _task_status(kind, send))
            if agent in ("", "_"):
                attempts = (_attempt_query((Attempt.at, Attempt.outcome, Attempt.error_kind), room, edges[0], now, task, text)
                            .options(load_only(*_CARD_FIELDS)))
                async for at, outcome, error, ref, card in await db.stream(attempts.execution_options(yield_per=512)):
                    if _visible_attempt(card, ref, rules):
                        status = ("problems" if error or outcome in ("timeout", "rate_limit", "error", "failed")
                                  else "confirmed" if outcome == "ok" else "actions")
                        journal_timeline.add(buckets, edges, at, status)
    return {"buckets": buckets, "total": sum(int(b[k]) for b in buckets for k in ("actions", "confirmed", "problems"))}
