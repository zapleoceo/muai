"""A blocked card that waits for an event outside Office: a login, a daily pass, a check by somebody else.

An answer that says to wait, or PM itself, parks the card in the usual wait of Room. The timer is the next check, never
a reason to hand the card out: only news from those who may confirm the event returns it to the queue.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.pm_engine import PM, PRIVATE_RECIPIENTS
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
from vera_shared.room.personal import private_recipient
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.transitions import HOLDER, By, drop_lease, move
from vera_shared.room.wait_link import wait_events

MARK = "Ждёт событие: "
CHECKED = "Событие не подтверждено, PM спросил ответственного и продлил ожидание"
CHECK_EVERY = timedelta(days=1)
#: Silent checks after which the other curator becomes responsible.
SILENT = 3
GIST = 400
_URL = re.compile(r"https?://\S+")
_CLAUSE = re.compile(r"[.!?;\n,:]+|\s[—–-]\s")
_VERB = (r"(?:подождать|ждать|жд[её]м|жди(?:те)?|подожди(?:те)?|дождаться|дожд[её]мся|дождись|дождитесь|ожидать|ожидаем|"
         r"пусть жд[её]т|wait for|keep waiting for)")
_EVENT = (r"(?:вход\w*|проход\w*|факт\w*|событи\w*|сообщени\w*|проверк\w*|подтверждени\w*|результат\w*|завтра|"
          r"login|pass|event|confirmation|result)")
#: The verb, adjectives, the event and whose it is. «Ждать бессмысленно», «ждём от тебя файлы» are something else.
_WAIT = re.compile(
    rf"(?:(?:и|а|просто|пока|теперь|нужно|надо) )*{_VERB} (?:до )?(?:(?:\w+(?:ого|его|ую|юю|ой|ей|ый|ий|ое|ее|ых|их)|the|nightly|daily) ){{0,3}}"
    rf"{_EVENT}(?: (?:{_EVENT}|dot|дуэта|claude-duet|codex-cloud|от|в|на|chatgpt|хаб|проде))*", re.I)
_KEEP = re.compile(r"карточк\w+ (?:пока )?не (?:выдавать|раздавать)(?: (?:повторно|исполнителю|никому))?", re.I)
_CURATOR = r"(?:dot|дуэт|claude-duet|pm)(?: (?:сам|самостоятельно))?"
#: What may stand beside the order to wait and gives nobody any work.
_NEUTRAL = re.compile(
    rf"да|пока|{_CURATOR} (?:сообщит|напишет|(?:проверит|проверяет|подтвердит)(?: (?:это|вход|событие|результат))?)|"
    r"карточк\w+ (?:пока )?не закрывать|исполнителю(?: карточки)? (?:вход )?не выполнять|не закрывать", re.I)
#: Any other order in a long answer means that an executor is needed.
_WORK = re.compile(
    rf"(?<!не )\b(?!{_VERB}\b)(?:\w{{2,}}(?:ать|ять|ить|еть|уть|ыть|оть|йти|ести)(?:ся)?|\w+(?:йте|ите|ьте)(?:сь)?|\w+[ауя]й|"
    r"вар[иі]ант\w*|метод|выбира\w+|бер[иу]|возьми|проверь|добавь|исправь|поставь|оставь|убери|замени|выложи|слей|закрой|открой|"
    r"запусти|спроси|сообщи|выпусти|почини|готовь|отправь|напиши|назначь|собери|обнови|пришли|поправь|подготовь|перепиши|удали|перенеси|сделай|создай|дополни|за тобой|нужен новый|нужна новая|потом|затем|"
    r"после этого|then|meanwhile|merge|continue|deploy|fix|use|add|check|run|close|open|publish|release|make|do|replace|set|send|"
    r"start|write)\b", re.I)
#: On a card whose code is released: a curator checks it, and it stays open until the fact.
_CHECKS = re.compile(rf"\b{_CURATOR} (?:проверяет|проверит|сообщит)\b", re.I)
_HOLD_OPEN = re.compile(r"\bне закрывать\b[^.!?\n]{0,60}\bдо\b[^.!?\n]{0,40}\b(?:факт|событи|результат|подтвержд|итог)", re.I)
_REQUEST = "pm-event-"
_NOT_YET = re.compile(r"\b(?:вход|событи|факт|результат|проход|проверк|подтвержден)\w* (?:(?:ещ[её]|пока) )?(?:нет|не)\b|"
                      r"\bне (?:состоял|наступил|произош|подтвержд[её]н)|\bnot yet\b", re.I)


def says_wait(text: str | None, *, released: bool = False) -> bool:
    """The answer only asks to wait. In doubt it does not: then the card goes to an executor, as before.

    Either every clause is a known one, or the answer explains at length but forbids handing the card out (on a released
    card: closing it before the fact that a curator checks) and names no work."""
    clauses = [" ".join(part.split()) for part in _CLAUSE.split(text or "") if part.strip()]
    waits = any(_WAIT.fullmatch(part) for part in clauses)
    if waits and all(any(known.fullmatch(part) for known in (_WAIT, _KEEP, _NEUTRAL)) for part in clauses):
        return True
    explicit = (waits and any(_KEEP.fullmatch(part) for part in clauses)
                or released and _HOLD_OPEN.search(text or "") and _CHECKS.search(text or ""))
    return bool(explicit) and not _WORK.search(text or "")


def is_request(message_id: str | None) -> bool:
    """A reply to this message may confirm the event, so its author is checked like an answer of a curator."""
    return bool(message_id and message_id.startswith(_REQUEST))


def marked(row: Task) -> bool:
    return row.status == "blocked" and bool(row.waiting_until) and (row.waiting_reason or "").startswith(MARK)


async def current(db: AsyncSession, row: Task) -> Event | None:
    """The event of this very wait. The text alone proves nothing: a holder may write the same."""
    if not marked(row):
        return None
    wait = (await wait_events(db, [row])).get(row.task_id)
    return wait if wait and wait.source_kind == SERVICE and (wait.data or {}).get("event_wait") else None


async def unread_answers(db: AsyncSession, row: Task, qid: int) -> bool:
    """Another answer that no executor has read may hold work."""
    return bool(await db.scalar(select(Question.qid).where(
        Question.room == row.room, Question.task_id == row.task_id, Question.status == "answered",
        Question.qid != qid).limit(1)))


async def start(db: AsyncSession, row: Task, what: str, responsible: str | None, now: datetime, *,
                qid: int | None = None) -> None:
    """The caller holds the card lock and has checked that nobody works on the card."""
    if row.status != "blocked":
        move(row, "blocked", by=By.RELEASE)
    drop_lease(row, HOLDER)
    row.waiting_reason = MARK + _URL.sub("", redact_view(what)).strip()[:GIST]
    row.waiting_decision_owner = None
    last = await db.scalar(select(func.max(Message.id)).where(Message.room == row.room)) or 0
    await _ask(db, row, responsible if responsible in PRIVATE_RECIPIENTS else "dot", now,
               {"after": last, "checks": 0, **({"qid": qid} if qid else {})})


async def _ask(db: AsyncSession, row: Task, responsible: str, now: datetime, data: dict) -> None:
    row.waiting_until = now + CHECK_EVERY
    row.updated_at = now
    event = await record_event(
        db, room=row.room, task_id=row.task_id, kind="waiting", agent=PM, at=now, source_kind=SERVICE,
        fencing_token=row.fencing_token, text=row.waiting_reason,
        data={**data, "event_wait": True, "responsible": responsible, "until_seconds": int(CHECK_EVERY.total_seconds())})
    await add_message(
        db, room=row.room, message_id=f"{_REQUEST}{event.id}", from_agent=PM, to_agent=responsible, task_id=row.task_id,
        status="request", body=(
            f"Карточка {row.task_id} ждёт событие, условие записано в ней. Исполнителю она не выдаётся. Когда событие "
            "наступит, ответь на это сообщение (in_reply_to) со status=done и своим instance и назови факт. "
            f"Следующая проверка {row.waiting_until:%d.%m %H:%M} UTC."))


async def news(db: AsyncSession, row: Task, wait: Event) -> Message | None:
    """Duet or a verified session of DOT confirms the event: a reply to the request of PM with status=done."""
    found = await db.scalars(select(Message).where(
        Message.room == row.room, Message.task_id == row.task_id, Message.id > wait.data["after"],
        Message.from_agent.in_(PRIVATE_RECIPIENTS), Message.status == "done",
        Message.in_reply_to.startswith(_REQUEST, autoescape=True)).order_by(Message.id.desc()))
    return next((message for message in found if private_recipient(message.from_agent, message.from_session)
                 and not _NOT_YET.search(message.body)), None)


async def check(db: AsyncSession, row: Task, wait: Event, now: datetime) -> str:
    """The time of the check has come and nothing is known: ask again, after `SILENT` checks ask the other curator."""
    data = wait.data
    checks, responsible = data["checks"] + 1, data["responsible"]
    if checks % SILENT == 0:
        responsible = next(name for name in PRIVATE_RECIPIENTS if name != responsible)
    await _ask(db, row, responsible, now, {**data, "checks": checks})
    return CHECKED
