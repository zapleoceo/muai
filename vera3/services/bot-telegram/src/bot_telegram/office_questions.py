"""Send each open Office question to its owner and correlate Telegram replies by message ID."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from html import escape

from aiogram.types import Message
from sqlalchemy import String, and_, cast, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room import questions
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.delivery_claim import classify_send_error

log = logging.getLogger(__name__)
KIND = "office_tg_question"
REPLY = "office_tg_reply"
HEADER = "Вопрос Офиса №"
CLOSED = ("done", "cancelled")
Send = Callable[[str, str], Awaitable[int]]


def _body(question: Question, title: str | None) -> str:
    heading = f"{HEADER}{question.qid} · {question.asked_by}\n{question.task_id}"
    if title and title != question.task_id:
        heading += " · " + redact_view(title)[:160]
    prompt = redact_view(question.question)
    footer = "\n\nОтветьте на это сообщение, чтобы передать ответ исполнителю."
    budget = 4096 - len(heading + footer + "\n\n")
    if len(prompt) > budget:
        prompt = prompt[:budget - 1] + "…"
    return f"{heading}\n\n{prompt}{footer}"


async def _claim() -> tuple[int, str] | None:
    """Commit a unique claim before sending. Never resend ambiguous Telegram outcomes."""
    now = utc_naive_now().isoformat()
    query = (select(Question, Task.title, Item)
             .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .outerjoin(Item, and_(Item.kind == KIND, Item.id == cast(Question.qid, String)))
             .where(Question.room == office_room(), Question.status == "open", Task.status.not_in(CLOSED),
                    or_(Item.id.is_(None), Item.body["retry_at"].as_string() <= now))
             .order_by(Question.qid).limit(1).with_for_update(of=Question, skip_locked=True))
    async with get_session() as db:
        found = (await db.execute(query)).first()
        if not found:
            return None
        question, title, claim = found
        if claim is None:
            claim = Item(kind=KIND, id=str(question.qid), body={})
            db.add(claim)
        claim.body = {"room": question.room, "task_id": question.task_id, "state": "sending",
                      "at": now, "attempts": claim.body.get("attempts", 0) + 1}
        return question.qid, _body(question, title)


def _reply_key(owner: int, bot: int, mid: int) -> str:
    return f"{owner}:{bot}:{mid}"


async def _settle(qid: int, owner: int, bot: int, receipt: int | None, error: Exception | None) -> None:
    async with get_session() as db:
        claim = await db.get(Item, (KIND, str(qid)), with_for_update=True)
        if claim is None or claim.body["state"] != "sending":
            return
        if type(receipt) is int and receipt > 0:
            claim.body = {**claim.body, "state": "sent", "message_id": receipt}
            db.add(Item(kind=REPLY, id=_reply_key(owner, bot, receipt),
                        body={"qid": qid, "task_id": claim.body["task_id"], "room": claim.body["room"]}))
        elif error is not None and classify_send_error(error) == "error":
            delay = max(getattr(error, "retry_after", 0), 30 * 2 ** min(5, claim.body["attempts"] - 1))
            retry = utc_naive_now() + timedelta(seconds=delay)
            claim.body = {**claim.body, "state": "rejected", "retry_at": retry.isoformat()}
        else:
            claim.body = {**claim.body, "state": "unknown"}


async def send_next(send: Send, owner: int, bot: int) -> bool:
    if not owner or not bot:
        return False
    row = await _claim()
    if row is None:
        return False
    qid, body = row
    try:
        receipt = await send(escape(body, quote=False), body)
    except Exception as exc:
        log.warning("Office question #%s delivery failed: %s", qid, type(exc).__name__)
        await _settle(qid, owner, bot, None, exc)
    else:
        await _settle(qid, owner, bot, receipt, None)
    return True


async def run_forever(send: Send, owner: int, bot: int) -> None:
    while True:
        try:
            sent = await send_next(send, owner, bot)
        except Exception as exc:
            log.warning("Office question pass failed: %s", type(exc).__name__)
            sent = False
        await asyncio.sleep(1 if sent else 10)


async def _answer(key: str, incoming: int, text: str) -> str | None:
    """None is an ordinary chat reply. Empty text means a replay of an accepted update."""
    async with get_session() as db:
        link = await db.get(Item, (REPLY, key), with_for_update=True)
        if link is None:
            return None
        if link.body.get("answer_message_id") == incoming:
            return ""
        room, task_id, qid = (link.body[k] for k in ("room", "task_id", "qid"))
        task = await db.get(Task, (room, task_id), with_for_update=True)
        if not task or task.status in CLOSED or room != office_room():
            return "Карточка больше не доступна для ответов."
        try:
            await questions.answer(room=room, task_id=task_id, qid=qid, text=text, s=db, require_open=True)
        except (questions.QuestionState, questions.QuestionNotFound):
            return f"Вопрос №{qid} уже закрыт или ответ получен. Запись не изменена."
        link.body = {**link.body, "answer_message_id": incoming}
        return f"Ответ на вопрос №{qid} записан в карточку {task_id} и передан исполнителю."


async def handle_reply(message: Message, owner: int, bot: int) -> bool:
    if not owner or not message.from_user or message.from_user.id != owner:
        return False
    original = message.reply_to_message
    if (not original or not original.from_user or original.from_user.id != bot
            or message.chat.type != "private" or message.chat.id != owner or original.chat.id != owner):
        return False
    key = _reply_key(owner, bot, original.message_id)
    try:
        result = await _answer(key, message.message_id, message.text or "")
    except Exception as exc:
        log.warning("Office reply failed: %s", type(exc).__name__)
        result = "Не удалось проверить ответ. Повторите его сообщением в ответ на вопрос."
    if result is None:
        if not (original.text or "").startswith(HEADER):
            return False
        # Telegram may deliver a reply before the sender has committed its receipt.
        result = "Вопрос ещё не связан с сообщением. Повторите ответ через несколько секунд или откройте карточку."
    if result:
        await message.reply(result, parse_mode=None)
    return True
