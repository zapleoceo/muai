"""Inputs that no department takes go to DOT and Claude Duet as a private card, not to the owner as a question."""
from __future__ import annotations

import re
from datetime import date, timedelta
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.alarm import already_raised, raise_alarm
from vera_shared.inbox.answer_intent import is_no_task_answer
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.read_policy import NAMES, Row, channel
from vera_shared.inbox.routing import JIRA_ONLY as JIRA_ONLY
from vera_shared.inbox.routing import PRIVATE_PROJECT as PRIVATE
from vera_shared.inbox.runtime_rapid import context, owner_question
from vera_shared.inbox.runtime_rapid.alarm_context import describe_alarm, describe_urgent
from vera_shared.inbox.runtime_rapid.alarm_facts import alarm_facts
from vera_shared.inbox.runtime_rapid.mark_read_gate import _PROVIDER_DONE, _receipt
from vera_shared.ingest.envelope import parse_content
from vera_shared.office import chat_answer
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import keep_request
from vera_shared.office.request_terms import kind_note
from vera_shared.room import task_open
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import owner_local, utc_naive_now

OWNER, ALARM, ALARM_REVIEW, NO_DEPARTMENT = "owner", "alarm", "alarm_review", "no_department"
NOTE = "отдел не нашёлся"
# Only DOT and Duet may take a card of this project (room.personal.private_recipient).
ALARM_WINDOW = timedelta(days=1)
VERIFY = "verify_answer"
_TITLES = {VERIFY: "Проверка ответа", OWNER: "Нужно решение", ALARM: "Тревога", ALARM_REVIEW: "Проверка сигнала",
           NO_DEPARTMENT: "Отдел не нашёлся"}
_STEPS = {
    VERIFY: chat_answer.REVIEW,
    OWNER: "Решить, что делать. Если без владельца нельзя, задать ему один вопрос в этой карточке.",
    ALARM: "Проверить тревогу. Владелец уже получил сообщение в Telegram. Записать, что это было.",
    ALARM_REVIEW: "Проверить исходное сообщение. Модель заметила возможную угрозу, подтверждения нет. "
                  "Владельца не уведомляли; при подтверждении реальной угрозы сообщить немедленно, "
                  "иначе закрыть как ложное срабатывание.",
    NO_DEPARTMENT: "Определить отдел. Рабочее передать отдельной карточкой с проектом, остальное решить самим. "
                   "Если проект чата знает только владелец, спросить его здесь один раз. Его ответ "
                   "«Всегда проект: название» закрепит чат, и новые сообщения оттуда придут уже с проектом.",
}
_NO_PROJECT = "rule:unknown_project"
REPEAT = "Повтор открытого вопроса · добавлено в карточку"
# Open cards «Нужно решение» looked at for a repeat: the newest of the last days.
REPEAT_WINDOW = timedelta(days=3)
REPEAT_CARDS = 50


def is_alarm(result: Row) -> bool:
    """A threat named by the dispatcher, or an exchange notice that no recorded owner action explains."""
    if (result.get("_dispatcher") or {}).get("reaction") == "security_alert":
        return True
    mark = result.get("security")
    return bool(mark) and not mark.get("hint")


_FINANCE_TOPICS = {"финансы", "зарплата"}
_SALARY = re.compile(r"зарплат|заработн|оклад|salary|payroll|\bwages?\b|lương", re.I)
_RECEIPT_RISK = re.compile(
    r"unauthori[sz]ed|fraud|suspicious|pending review|action required|payment due|new device|"
    r"payment failed|declined|not received|not completed|on hold|unpaid|"
    r"new (?:login|sign.?in)|password (?:changed|reset)|withdrawal request|"
    r"(?:please|must) (?:verify|confirm|pay|send)|"
    r"подозрительн|мошенн|несанкционир|не удалось|не получен|не выполнен|отклон[её]н|требуется действие|подтвердите|"
    r"ожидает проверк|новый вход|новое устройство|запрос на вывод|пароль измен", re.I)


def _past_event_date(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value[:10]) <= owner_local(utc_naive_now()).date()
    except ValueError:
        return False


def settled_finance_notice(row: Row, result: Row) -> bool:
    """Suppress urgency, not the event or its score, only on a completed, quiet money notification."""
    triage, meta = row.get("triage") or {}, row.get("meta") or {}
    audit = result.get("_dispatcher") or {}
    if (row.get("source") != "gmail" or row.get("status") != "done" or row.get("nature") != "world_event"
            or meta.get("direction") != "received" or meta.get("attachment_names") or not row.get("content")
            or triage.get("needs_action") is not False or row.get("owner_answer")
            or is_alarm(result) or result.get("security") or audit.get("agent_instruction")):
        return False
    topics, signals = triage.get("topics"), triage.get("signals")
    if not isinstance(topics, list) or not isinstance(signals, list) or not signals:
        return False
    topics = {str(topic).casefold() for topic in topics}
    if "финансы" not in topics or not topics <= _FINANCE_TOPICS:
        return False
    if not all(isinstance(signal, dict) and signal.get("type") in ("event", "news")
               and _past_event_date(signal.get("date")) for signal in signals):
        return False
    subject = str(meta.get("subject") or "").strip()
    if not _receipt(subject):
        return False
    words = "\n".join([subject, parse_content(row["content"]).body,
                       *(str(signal.get("summary") or "") for signal in signals)])
    # A spurious salary tag is possible. A real salary notification/ambiguous subject stays visible.
    if _SALARY.search(words) or "зарплата" in topics and not _PROVIDER_DONE.fullmatch(subject):
        return False
    return not _RECEIPT_RISK.search(words)


def is_urgent(row: Row, result: Row) -> bool:
    """Effective urgency, independent of the memory importance and true security alarms."""
    meta, audit = row.get("meta") or {}, result.get("_dispatcher") or {}
    return (bool(audit.get("urgent"))
            and audit.get("reaction") not in ("spam", "no_action", "expected")
            and not (meta.get("is_channel") is True or meta.get("chat_kind") == "channel")
            and not settled_finance_notice(row, result))


def _talk(row: Row) -> str:
    return sha256(repr(context.thread({"account": None, "meta": {}, **row})).encode()).hexdigest()


def _text(row: Row) -> str:
    """A digest of the words. Empty for a bare attachment: two photos are not a repeat."""
    words = " ".join(parse_content(row.get("content")).body.split())
    return sha256(words.encode()).hexdigest() if re.sub(r"\[[^\]]*\]", "", words).strip() else ""


def public_news_alarm(row: Row, result: Row) -> bool:
    """A third-party broadcast about a general threat is not a threat to the owner."""
    meta = row.get("meta") or {}
    triage = row.get("triage") or {}
    if (row.get("source") != "telegram" or result.get("security")
            or (result.get("_dispatcher") or {}).get("reaction") != "security_alert"
            or meta.get("is_channel") is not True or meta.get("is_group") is not False
            or meta.get("owner_participates") is not False or meta.get("author_role") != "counterparty"
            or meta.get("direction") != "received" or row.get("owner_answer")
            or row.get("nature") != "world_event" or row.get("project") != "news"
            or triage.get("needs_action") is not False):
        return False
    signals = triage.get("signals") or []
    return bool(signals) and all(isinstance(signal, dict) and signal.get("type") == "news" for signal in signals)


def _photo_alarm_needs_review(row: Row, result: Row) -> bool:
    """A model-only alarm on captionless, machine-described Telegram media is not evidence of a threat."""
    if (row.get("source") != "telegram" or result.get("security")
            or (result.get("_dispatcher") or {}).get("reaction") != "security_alert"):
        return False
    triage = row.get("triage") or {}
    if triage.get("needs_action") is True or triage.get("signals"):
        return False
    body = parse_content(row.get("content")).body
    original, marker, _description = body.partition("\n--- recognized photo ---")
    return bool(marker) and original.strip() == "[photo]"


async def outcome(db: AsyncSession, ticket: Row, row: Row, result: Row, route: str) -> str | None:
    """Why DOT and Duet get this input, or None when the ordinary route stays."""
    if (result.get("project") in JIRA_ONLY or route == "work" or ticket.get("revisit")
            or is_no_task_answer(row.get("owner_answer"))):
        return None
    if public_news_alarm(row, result):
        return None
    if is_alarm(result) and route != "linked":
        return ALARM_REVIEW if _photo_alarm_needs_review(row, result) else ALARM
    # An open question still waits for the owner. After an answer nobody asks the owner again.
    if route != "ask" or not row.get("owner_answer") and await db.get(Item, (QUESTION, str(row["id"]))):
        return None
    if result.get("_verify_answer") and chat_answer.target(row["source"], row.get("meta")):
        return VERIFY
    if await owner_question.enqueue(db, row, result):
        return None
    choice = row.get("_project_choice")
    unknown = (row.get("_unplaced") or (result.get("_dispatcher") or {}).get("by") == _NO_PROJECT
               or bool(choice) and choice.reason == "unknown_project")
    return NO_DEPARTMENT if unknown else OWNER


async def open_repeat(db: AsyncSession, row: Row) -> Task | None:
    """An open card «Нужно решение» about the same words in the same chat, locked. None: this is not a repeat.

    The rule of a repeated notice (`_talk` and `_text`): the same dialog and the same words. A bare attachment is
    never a repeat. The newest cards are looked at first. A card closed while it was being locked is not joined:
    the lock reads it again (`populate_existing`) and its status is checked once more."""
    text = _text(row)
    if not text:
        return None
    talk, own = _talk(row), f"vera-inbox-{row['id']}"
    cards = await db.scalars(select(Task).where(
        Task.room == office_room(), Task.task_id.startswith("vera-inbox-"), Task.task_id != own,
        Task.status.in_(LIVE_STATUSES), Task.title.startswith(_TITLES[OWNER] + " · "),
        Task.created_at >= utc_naive_now() - REPEAT_WINDOW).order_by(Task.created_at.desc()).limit(REPEAT_CARDS))
    for card in list(cards):
        ident = next((ref.get("ref") for ref in card.refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"),
                     None)
        event = await db.get(EventRow, int(ident)) if str(ident or "").isdigit() else None
        if event is None or event.source != row.get("source"):
            continue
        earlier = {"id": event.id, "source": event.source, "account": event.account, "meta": event.metadata_ or {},
                   "content": event.content_text}
        if _talk(earlier) == talk and _text(earlier) == text:
            locked = await db.get(Task, (card.room, card.task_id), with_for_update=True, populate_existing=True)
            if locked is not None and locked.status in LIVE_STATUSES:
                return locked
    return None


async def open_card(db: AsyncSession, row: Row, result: Row, kind: str) -> str:
    """The card, its reason in the event data and the caller's receipt commit together."""
    ident, room = row["id"], office_room()
    key = f"vera-inbox-{ident}"
    project = result.get("project")
    brief = context.brief(result.get("question") or "") or context.brief(result.get("brief") or "")
    step = f"{_STEPS[kind]} [Источник](https://my.zapleo.com/#event:{ident})."
    if project and project != PRIVATE:
        step += f" Проект: {project}."
    if row.get("owner_answer"):
        step += (f" На вопрос ответил агент {by}, не владелец, ответ записан во входящем."
                 if (by := row.get("answer_agent")) else " Владелец уже ответил, ответ записан во входящем.")
    elif kind in (OWNER, NO_DEPARTMENT) and (matter := result.get("matter")):
        step += f" {kind_note(matter)}"
    step += context.remarks(row, result)
    if brief and kind not in (ALARM, ALARM_REVIEW):
        step += f" Суть: {brief}"
    card, created = await task_open.open_in_session(
        db, room=room, task_id=key, agent="office_dashboard",
        title=f"{_TITLES[kind]} · {NAMES[channel(row['source'])]} · №{ident}", project=PRIVATE,
        priority=1 if kind in (ALARM, ALARM_REVIEW) or is_urgent(row, result) or result["importance"] >= 70 else 2, auto_pickup=True,
        responsible="DOT" if kind == VERIFY else SERVER_DISPATCHER, next_action=step,
        refs=[{"kind": "event", "ref": str(ident)}])
    if created:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent="office_dashboard",
                           source_kind="service", text=_TITLES[kind], data=facts(kind))
        await keep_request(db, room, key, ident)
        if result.get("_owner_question_unavailable"):
            await owner_question.escalate(db, key)
        if kind == VERIFY:
            await chat_answer.note_preview(db, key, row["meta"])
    elif not any(ref.get("kind") == "event" and ref.get("ref") == str(ident) for ref in card.get("refs") or []):
        raise ValueError("inbox task id conflict")
    return key


def facts(kind: str) -> Row:
    """Countable marks: the same ones go to the receipt and to the card event."""
    return {"handover": kind, **({"department": NOTE} if kind == NO_DEPARTMENT else {})}


def marks(kind: str) -> Row:
    """Nothing waits for the owner any more. An alarm stays an alarm in the feed."""
    return facts(kind) if kind == ALARM else {**facts(kind), "dispatcher_reaction": "assign"}


def reason(kind: str) -> str:
    return f"{_TITLES[kind]} · передано DOT и Claude Duet"


async def announce(db: AsyncSession, row: Row, result: Row, task: str | None) -> bool:
    """Queue the one Telegram notice. Old or repeated inputs never raise it again."""
    if result.get("_owner_question_queued"):
        return False
    alarm = is_alarm(result)
    if (not (alarm or is_urgent(row, result)) or public_news_alarm(row, result) or _photo_alarm_needs_review(row, result)
            or row["received_at"] < utc_naive_now() - ALARM_WINDOW):
        return False
    talk, text = _talk(row), _text(row)
    if not alarm and text and await already_raised(db, talk, text):
        return False  # The same message once more. A threat is never held back.
    explained = describe_alarm(row, result) if alarm else describe_urgent(row, result)
    description = explained.description + (" Услышано в разговоре." if context.heard(row) else "")
    return await raise_alarm(db, row["id"], channel=NAMES[channel(row["source"])], system=explained.system,
                             action=explained.action, task_id=task, description=description, urgent=not alarm,
                             talk=talk, text=text, facts=alarm_facts(row))
