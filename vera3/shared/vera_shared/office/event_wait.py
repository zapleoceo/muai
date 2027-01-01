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
from vera_shared.office.pm_engine import PM, PRIVATE_RECIPIENTS, asks_curator
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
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
_CLAUSE = re.compile(r"[.!?;,:\n]+|\s[—–-]\s")
_WAIT = re.compile(r"\W*(?:(?:и|а|просто|пока|только|теперь|нужно|надо|карточк\w*|исполнител\w*)\s+)*"
                   r"(?:ждать|жд[её]м|жди(?:те)?|дождаться|дожд[её]мся|дождитесь|ожидать|ожидаем|wait for|keep waiting)\b", re.I)
_NO_HANDOUT = re.compile(r"\bне (?:выдавать|раздавать|возвращать в (?:общую )?очередь)\b", re.I)
#: «Ждать не нужно» is the opposite.
_DENIED = re.compile(r"\bне (?:нужно|надо|стоит|требуется|обязательно|следует)\b|\bнезачем\b|\bбольше не\b", re.I)
#: The answer also names work, so the card goes to an executor.
_WORK = re.compile(r"(?<!не )\b(?:продолж(?:ай|айте|ать|аем)|(?:с)?дела(?:й|йте|ть)|исправ(?:ь|ьте|ить)|доработа(?:й|йте|ть)|"
                   r"реализу(?:й|йте)|реализовать|выпусти(?:те|ть)?|выложи(?:те|ть)?|запусти(?:те|ть)?|потом|затем|после этого|"
                   r"continue|then)\b", re.I)
#: On a card whose code is released «не закрывать до подтверждённого факта» leaves nothing to do but wait.
_HOLD_OPEN = re.compile(r"\bне закрыва\w+\b[^.!?\n]{0,60}\bдо\b[^.!?\n]{0,40}\b(?:факт|событи|результат|подтвержд|итог)", re.I)


def says_wait(text: str | None, *, released: bool = False) -> bool:
    """The answer only asks to wait. In doubt it does not: then the card goes to an executor, as before."""
    text = text or ""
    if _WORK.search(text):
        return False
    return bool(any(_WAIT.match(part) and not _DENIED.search(part) for part in _CLAUSE.split(text))
                or _NO_HANDOUT.search(text) or released and _HOLD_OPEN.search(text))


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
        db, room=row.room, message_id=f"pm-event-{event.id}", from_agent=PM, to_agent=responsible, task_id=row.task_id,
        status="request", body=(
            f"Карточка {row.task_id} ждёт событие, условие записано в ней. Исполнителю она не выдаётся. Когда событие "
            "наступит, ответь по этой карточке сообщением со status=done и назови факт. "
            f"Следующая проверка {row.waiting_until:%d.%m %H:%M} UTC."))


async def news(db: AsyncSession, row: Task, wait: Event) -> Message | None:
    """The event is confirmed by Duet or DOT with status=done. An answer to a question is not such a word."""
    found = await db.scalars(select(Message).where(
        Message.room == row.room, Message.task_id == row.task_id, Message.id > wait.data["after"],
        Message.from_agent.in_(PRIVATE_RECIPIENTS), Message.status == "done").order_by(Message.id.desc()))
    return next((message for message in found if not asks_curator(message.in_reply_to)), None)


async def check(db: AsyncSession, row: Task, wait: Event, now: datetime) -> str:
    """The time of the check has come and nothing is known: ask again, after `SILENT` checks ask the other curator."""
    data = wait.data
    checks, responsible = data["checks"] + 1, data["responsible"]
    if checks % SILENT == 0:
        responsible = next(name for name in PRIVATE_RECIPIENTS if name != responsible)
    await _ask(db, row, responsible, now, {**data, "checks": checks})
    return CHECKED
