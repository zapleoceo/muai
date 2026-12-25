"""Bounded evidence for the nightly analyst. Nothing in a returned string is an instruction."""
from __future__ import annotations

import re
import unicodedata
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from urllib.parse import quote
from uuid import uuid4

from sqlalchemy import String, and_, cast, select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_inbox import OwnerActionRow as Action
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Change
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.office.intake_common import office_room
from vera_shared.office.question_route import jira_only
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.redact_view import MASK, redact_view
from vera_shared.room.owner_actions import OWNER_DEFAULT_REASON
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state

JOURNAL = "prompt_feedback"
AUTOMATIC: ContextVar[bool] = ContextVar("automatic_prompt_edit", default=False)
_TOPICS = {
    "доступ": r"доступ|прав[аоу]|полномоч",
    "маршрут": r"маршрут|назнач|переда|проект|исполнител",
    "сроки": r"сроч|срок|время|опозд|приоритет",
    "стоимость": r"стоимост|дешев|подписк|эконом",
    "финансы": r"плат[её]ж|оплат|ден[еь]|финанс|банк|транзакц",
    "дубликаты": r"повтор|дубл|дважды|одинаков",
    "проверка": r"проверк|проверя|отк\b|тест|качеств",
    "уведомления": r"telegram|телеграм|уведом|отправ|сообщен",
    "обработка входящих": r"игнор|письм|спам|входящ|уточн",
    "результат": r"ответ|кратк|понятн|результат|итог|ссылк",
}
_CHANGES = {
    "cancelled": "Отмена", "unblocked": "Продолжение", "resumed": "Возобновление",
    "paused": "Пауза", "question_closed": "Закрытие вопроса", "metadata_updated": "Изменение задачи",
    "watchdog_action": "Решение по ожиданию", "wait_resolved": "Снятие ожидания",
    "recovered": "Восстановление", "start_approved": "Разрешение продолжить",
}
_EDITS = {
    "common_rule": "Общие правила Входящих", "project_rule": "Правила проекта",
    "agent_rule": "Правила агента", "prompt": "Промпт инструмента",
    "role_prompt": "Промпт должности", "retry": "Владелец запросил повторный разбор",
    "create_task": "Владелец запросил постановку задачи",
    "nightly_accepted": "Владелец принял ночное предложение",
}
QA_REJECTED, OVERRIDE, ACCEPTED = "qa_rejected", "dispatcher_override", "nightly_accepted"
_QA_LABEL = "ОТК отклонил работу"
_OVERRIDE_LABEL = "Владелец изменил решение диспетчера"
# Cards the dispatcher opened itself. Its later choices are service events; a human change is the owner's.
_DISPATCHER_AUTHOR = "office_dashboard"
_OVERRIDES = ("cancelled", "metadata_updated")
EFFECT_WINDOW = timedelta(days=7)
EFFECT_MIN = 5
LITTLE = "Мало данных: вывода нет"
_PRIVATE = re.compile(
    r"(?i)(?:\S*[@＠]\S+|(?:https?://|tg://|www\.)\S+|(?:[A-Z]:[\\/]|/home/|/Users/)\S+|"
    r"\+?\d(?:[\s.()\-]*\d){3,}|[a-z0-9_-]{24,}|"
    r"(?:пароль|секрет|пин[- ]?код|код подтверждения|токен|password|bearer)\s*[:=]?\s*\S+)")


def _safe(text: str) -> str:
    value = unicodedata.normalize("NFKC", text)
    value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    value = re.split(r"(?im)^\s*(?:>|from:|от:|пересланное сообщение|[- ]*forwarded message)", value, maxsplit=1)[0]
    value = _PRIVATE.sub(MASK, redact_view(value))
    return " ".join(value.split())[:500] or MASK


def _topics(text: str) -> str:
    found = [key for key, pattern in _TOPICS.items() if re.search(pattern, text, re.I)]
    return " · ".join(found)


def _utc(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _agents(tool: str) -> list[str]:
    if tool in ROLE_BY_TOOL:
        return list(dict.fromkeys((tool, ROLE_BY_TOOL[tool])))
    return [tool] if tool in ROLES else ["dispatcher", "secretary"]


def _row(key, at, kind, project, agent, context, feedback, evidence):
    return {"id": key, "at": at.isoformat() + "Z", "kind": kind,
            "project": inbox_project_key(project), "agents": _agents(agent), "context": context[:240],
            "feedback": _safe(feedback), "evidence": evidence}


async def note_edit(kind: str, *, agent="dispatcher", project=None, text="", revert=False, event_id=None):
    """Called only at authenticated interactive write paths, never by the prompt runtime."""
    if AUTOMATIC.get() or VIA_MCP.get() or agent == "nightly-analyst":
        return
    key = uuid4().hex
    if kind == "create_task":
        key = f"task-{event_id}"
        if await state.find(JOURNAL, key):
            return
    await state.put(JOURNAL, key, {
        "at": utc_naive_now().isoformat(), "room": office_room(), "kind": kind,
        "project": inbox_project_key(project), "agent": agent, "event_id": event_id,
        "topics": _topics(text), "revert": revert,
    })


def _prompt_owner(key: str) -> tuple[str, str | None]:
    """Agent and project of a catalog key, without reading the prompt."""
    scope, _, rest = key.partition(":")
    if scope == "project":
        return "dispatcher", rest
    service, _, name = rest.partition(":")
    if scope in ("tool", "role") and service == "sniffer":
        return "sniffer", None
    return (name if scope in ("tool", "role") and name else "dispatcher"), None


async def note_accepted(proposal: dict, *, edited: bool) -> None:
    """The owner's approval of a nightly proposal. Its save runs as AUTOMATIC, so note_edit stays silent."""
    if VIA_MCP.get():
        return
    key = "accepted-" + proposal["id"]
    if await state.find(JOURNAL, key):
        return
    agent, project = _prompt_owner(proposal["key"])
    await state.put(JOURNAL, key, {
        "at": utc_naive_now().isoformat(), "room": office_room(), "kind": ACCEPTED,
        "project": inbox_project_key(project), "agent": agent, "event_id": None,
        "topics": _topics(proposal.get("reason") or ""), "revert": False, "edited": edited,
    })


async def _notes(db, start, end):
    rows, pending = [], []
    docs = await db.scalars(select(Doc.body).where(
        Doc.kind == JOURNAL, Doc.body["room"].as_string() == office_room(),
        Doc.body["at"].as_string() >= start.isoformat(), Doc.body["at"].as_string() < end.isoformat()))
    for doc in docs:
        kind = doc["kind"]
        if kind not in _EDITS or doc.get("project") in {"sim", "veranda"}:
            continue
        at = datetime.fromisoformat(doc["at"])
        key = "edit-" + doc["id"]
        if kind in {"retry", "create_task"}:
            pending.append((doc["event_id"], key, at, kind, _EDITS[kind]))
            continue
        if kind == ACCEPTED:
            how = "с правкой владельца" if doc.get("edited") else "без изменений"
            row = _row(key, at, kind, doc["project"], doc["agent"], _EDITS[kind],
                       f"{_EDITS[kind]} · {how} · {doc['topics']}".strip(" ·"), "#prompt-proposals")
            if doc["agent"] == "sniffer":
                row["agents"] = ["sniffer"]
            rows.append(row)
            continue
        link = "#agents-live" if kind in {"prompt", "role_prompt"} else "#projects" if kind == "project_rule" else "#inbox"
        action = "Возвращена предыдущая версия" if doc["revert"] else "Ручная правка"
        row = _row(key, at, kind, doc["project"], doc["agent"], _EDITS[kind],
                   f"{action} · {_EDITS[kind]} · {doc['topics']}".strip(" ·"), link)
        if doc["project"] == "sniffer" and kind == "prompt":
            row["agents"] = ["sniffer"]
        rows.append(row)
    expected = await db.execute(select(Action.id, Action.used_event_id, Item.decided_at)
        .join(Item, Item.owner_action_id == Action.id).where(
            Action.source == "owner_retro", Action.confirmed.is_(True), Action.recorded_by == "owner",
            Item.source_kind == "event", Item.source_ref == cast(Action.used_event_id, String),
            Item.decided_at >= start, Item.decided_at < end))
    for ident, event_id, at in expected:
        pending.append((event_id, f"expected-{ident}", at, "expected", "Владелец подтвердил ожидаемое уведомление"))
    return rows, pending


async def _eligible(db, ids):
    from dashboard.console.inbox import history_scope
    from dashboard.console.inbox.policy import CHANNELS, SYSTEM, visible

    eligible = {}
    finance = aliased(Doc)
    for index in range(0, len(ids), 200):
        page = ids[index:index + 200]
        allowed = set(page) - await history_scope.excluded(db, page)
        for ident, project, source, meta, decision in await db.execute(select(
                Event.id, Event.project, Event.source, Event.metadata_, finance.body["decision"].as_string())
                .outerjoin(finance, and_(finance.kind == "finance_event_result", finance.id == cast(Event.id, String)))
                .where(Event.id.in_(allowed), Event.triage_status != "hidden", Event.source.in_(CHANNELS + SYSTEM))):
            if visible({"source": source, "meta": meta}):
                eligible[ident] = project, "finance" if decision == "clarify" else "dispatcher"
    return eligible


async def _inbox(db, start, end, pending):
    from dashboard.console.inbox import history_scope

    answers = {}
    for key, body in await db.execute(select(Doc.id, Doc.body).where(
            Doc.kind == CLARIFICATION, Doc.body["room"].as_string() == office_room(),
            Doc.body["status"].as_string() == "answered",
            Doc.body["answered_at"].as_string() >= start.isoformat(),
            Doc.body["answered_at"].as_string() < end.isoformat())):
        event_id = body.get("event_id")
        if (type(event_id) is int and 0 < event_id < 2**63 and str(event_id) == key and not body.get("via_mcp")
                and isinstance(body.get("answer"), str) and not history_scope.protected_facts(body)):
            answers[event_id] = body
    ids = sorted(set(answers) | {p[0] for p in pending if type(p[0]) is int})
    eligible = await _eligible(db, ids)
    rows = []
    for ident, (project, agent) in eligible.items():
        if body := answers.get(ident):
            at = _utc(datetime.fromisoformat(body["answered_at"]))
            context = "Уточнение входящего · " + _topics(body.get("question") or "")
            rows.append(_row(f"inbox-{ident}", at, "clarification", body.get("project") or project,
                             agent, context, body["answer"], f"#event:{ident}"))
    for ident, key, at, kind, label in pending:
        if ident in eligible:
            rows.append(_row(key, at, kind, eligible[ident][0], "dispatcher", "Входящие", label, f"#event:{ident}"))
    return rows


async def _tasks(db, start, end):
    room = office_room()
    rows = []
    links = {}
    changes = await db.execute(select(Change.id, Change.task_id, Change.at, Change.kind,
                                       Change.text, Change.data, Task.project, Task.title, Task.refs,
                                       Task.created_by, Task.personal)
        .join(Task, and_(Task.room == Change.room, Task.task_id == Change.task_id))
        .where(Change.room == room, Change.agent == "owner", Change.at >= start, Change.at < end,
               Change.kind.in_((*_CHANGES, "answered")),
               (Change.source_kind == "human") | (Change.kind == "answered")).order_by(Change.id))
    ignored, seen = set(), set()
    for change in changes:
        ident, task, at, kind, text, data, project, title, refs, creator, _ = change
        if (data or {}).get("via_mcp"):
            ignored.add(data.get("answer_id"))
            continue
        if kind == "answered" or inbox_project_key(project) in {"sim", "veranda"}:
            continue
        # One owner "continue" can write resumed + unblocked for the same card.
        signature = task, at, text
        if kind == "unblocked" and signature in seen:
            continue
        if kind == "resumed":
            seen.add(signature)
        links[f"task-{ident}"] = _source_ids(task, refs)
        said = "" if text == OWNER_DEFAULT_REASON else text
        if creator == _DISPATCHER_AUTHOR and kind in _OVERRIDES:
            if is_personal(change):
                del links[f"task-{ident}"]
                continue
            # Only the kind of change and a topic from the closed list: never the owner's words.
            rows.append(_row(f"task-{ident}", at, OVERRIDE, project, "dispatcher",
                             f"{_OVERRIDE_LABEL} · {_topics(title or '')}".strip(" ·"),
                             f"{_OVERRIDE_LABEL} · {_CHANGES[kind]} · {_topics(said or '')}".strip(" ·"),
                             _task_link(room, task)))
            continue
        rows.append(_row(f"task-{ident}", at, kind, project, "pm",
                         _CHANGES[kind] + " · " + _topics(title or ""), said or _CHANGES[kind], _task_link(room, task)))
    query = (select(Answer.id, Answer.answered_at, Answer.text, Question.task_id, Question.question,
                    Question.asked_by, Task.project, Task.refs, Task.paths)
             .join(Question, Question.qid == Answer.qid)
             .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .where(Question.room == room, Answer.answered_by == "owner",
                    Answer.answered_at >= start, Answer.answered_at < end))
    for row in await db.execute(query):
        ident, at, text, task, question, asker, project, refs, _ = row
        if ident in ignored or jira_only(row) or inbox_project_key(project) in {"sim", "veranda"} or asker == "nightly-analyst":
            continue
        agent = asker if asker in ROLES or asker in ROLE_BY_TOOL else "pm"
        links[f"answer-{ident}"] = _source_ids(task, refs)
        rows.append(_row(f"answer-{ident}", at, "answer", project, agent,
                         "Вопрос по задаче · " + _topics(question), text, _task_link(room, task)))
    rows.extend(await _refusals(db, room, start, end, links))
    ids = sorted({i for refs in links.values() for i in refs if i})
    eligible = await _eligible(db, ids)
    return [row for row in rows if links[row["id"]] <= eligible.keys()]


async def _refusals(db, room, start, end, links):
    """Verdicts of ОТК that returned the work. A technical refusal judged nothing and is left out."""
    rows = []
    verdicts = await db.execute(select(Change.id, Change.task_id, Change.at, Change.data,
                                        Task.project, Task.personal, Task.title, Task.refs)
        .join(Task, and_(Task.room == Change.room, Task.task_id == Change.task_id))
        .where(Change.room == room, Change.kind == QA_REJECTED, Change.at >= start, Change.at < end)
        .order_by(Change.id))
    for verdict in verdicts:
        data = verdict.data or {}
        review = data.get("review")
        if (not isinstance(review, str) or not review.strip() or is_personal(verdict)
                or inbox_project_key(verdict.project) in {"sim", "veranda"}):
            continue
        developer = data.get("developer")
        agent = developer if developer in ROLES or developer in ROLE_BY_TOOL else "pm"
        key = f"qa-{verdict.id}"
        links[key] = _source_ids(verdict.task_id, verdict.refs)
        # The review may quote code, paths or the card. Only the topics of its reason leave the card.
        rows.append(_row(key, verdict.at, QA_REJECTED, verdict.project, agent,
                         f"{_QA_LABEL} · {_topics(verdict.title or '')}".strip(" ·"),
                         f"{_QA_LABEL} · {_topics(review)}".strip(" ·"), _task_link(room, verdict.task_id)))
    return rows


def _source_ids(task, refs):
    inputs = [str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"]
    if task.startswith("vera-inbox-"):
        inputs.append(task.removeprefix("vera-inbox-"))
    return {int(value) if value.isdecimal() and len(value) <= 19 and int(value) < 2**63 else 0
            for value in inputs}


def _task_link(room, key):
    if not all(redact_view(s) == s and re.fullmatch(r"[\w.-]{1,128}", s) for s in (room, key)):
        return "#tasks"
    return f"#task:{quote(room, safe='')}:{quote(key, safe='')}"


async def _shares(db, start, end, project):
    """Counts only: active Office cards, the ones with an owner-answered question, ОТК verdicts."""
    room = office_room()

    def scoped(value):
        key = inbox_project_key(value)
        return key not in {"sim", "veranda"} and (project is None or key == project)

    on_card = and_(Task.room == Change.room, Task.task_id == Change.task_id)
    active = await db.execute(select(Change.task_id, Task.project).distinct().join(Task, on_card).where(
        Change.room == room, Change.at >= start, Change.at < end, Change.kind != "heartbeat"))
    cards = {task for task, value in active if scoped(value)}
    asked = await db.execute(select(Question.task_id, Task.project).distinct()
        .join(Answer, Answer.qid == Question.qid)
        .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
        .where(Question.room == room, Question.asked_at >= start, Question.asked_at < end,
               Question.asked_by != "nightly-analyst", Answer.answered_by == "owner"))
    questions = {task for task, value in asked if scoped(value)}
    cards |= questions
    verdicts = await db.execute(select(Change.kind, Change.data, Task.project).join(Task, on_card).where(
        Change.room == room, Change.at >= start, Change.at < end, Change.kind.in_(("qa_passed", QA_REJECTED))))
    judged = [kind for kind, data, value in verdicts if (data or {}).get("review") and scoped(value)]
    return {"cards": len(cards), "asked": len(questions),
            "reviews": len(judged), "rejected": judged.count(QA_REJECTED)}


def _compare(before, after, part, whole):
    if before[whole] < EFFECT_MIN or after[whole] < EFFECT_MIN:
        return {"before": None, "after": None, "text": LITTLE}
    shares = [round(side[part] / side[whole], 3) for side in (before, after)]
    return {"before": shares[0], "after": shares[1],
            "text": f"До {shares[0]:.0%} из {before[whole]}, после {shares[1]:.0%} из {after[whole]}"}


async def effect(at: datetime, *, project: str | None = None, now: datetime | None = None) -> dict:
    """Equal windows before and after an accepted change. It measures the whole scope, not the cause."""
    at, now = _utc(at), _utc(now or utc_naive_now())
    span = min(EFFECT_WINDOW, max(now - at, timedelta(0)))
    key = inbox_project_key(project) if project else None
    empty = {"cards": 0, "asked": 0, "reviews": 0, "rejected": 0}
    before = after = empty
    if span > timedelta(0):
        async with get_session() as db:
            before = await _shares(db, at - span, at, key)
            after = await _shares(db, at, at + span, key)
    return {"days": round(span / timedelta(days=1), 1), "project": key, "before": before, "after": after,
            "questions": _compare(before, after, "asked", "cards"),
            "rejections": _compare(before, after, "rejected", "reviews")}


async def collect_feedback(start: datetime, end: datetime) -> list[dict]:
    """All eligible owner signals in UTC [start, end), with stable IDs for replay."""
    start, end = _utc(start), _utc(end)
    if end <= start:
        return []
    async with get_session() as db:
        rows, pending = await _notes(db, start, end)
        rows.extend(await _inbox(db, start, end, pending))
        rows.extend(await _tasks(db, start, end))
    return sorted(rows, key=lambda item: (datetime.fromisoformat(item["at"]), item["id"]))
