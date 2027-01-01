"""Send each open Office question to its owner and correlate Telegram replies by message ID."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from html import escape
from typing import Any

from aiogram.types import Message
from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.tx_retry import run_transaction
from vera_shared.office import advocate_text, owner_text, pm_engine
from vera_shared.office.intake_common import office_room
from vera_shared.office.question_handoff import route_next, silence_counts
from vera_shared.office.question_route import in_jira
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.room.office_source import task_original_link
from vera_shared.room.task_number import task_number
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.telegram_send import Send
from vera_shared.timeutil import utc_naive_now

from bot_telegram.office_followup import record_reply
from bot_telegram.office_links import numbered_message
from bot_telegram.office_question_text import curator_words, question_body
from bot_telegram.office_receipts import (
    HEADER,
    INCOMING,
    KIND,
    REMINDED,
    REPEATED,
    REPLY,
    Delivery,
    carried,
    claim_incoming,
    due_again,
    recover,
    reserve,
    settle,
    settle_unclear,
)

log = logging.getLogger(__name__)
CLOSED = FINAL_STATUSES
REMIND_AFTER = timedelta(days=1)
ROUTED_PER_PASS = 20


async def _new_receipt(db: AsyncSession, qid: int, kind: str = KIND, body: dict[str, Any] | None = None) -> Item | None:
    """None: another bot has claimed this question since our read."""
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = await db.scalar(insert(Item).values(kind=kind, id=str(qid), body=body or {})
                           .on_conflict_do_nothing(index_elements=["kind", "id"]).returning(Item.id))
    return await db.get(Item, (kind, made)) if made is not None else None


async def _unchanged(db: AsyncSession, receipt: Item) -> bool:
    """Lock the receipt and read it again. The lock of the question does not cover it: a bot whose query began before
    the other one committed gets the question with the old receipt."""
    seen = receipt.body
    await db.refresh(receipt, with_for_update=True)
    return bool(receipt.body == seen)


async def _claim() -> Delivery | None:
    """Commit a unique claim before sending. An ambiguous outcome is repeated once, with a note."""
    moment, mark, written = utc_naive_now(), aliased(Item), aliased(Item)
    now = moment.isoformat()
    query = (select(Question, Task, Item, pm_engine.confirmation(), pm_engine.advice(), written)
             .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .outerjoin(Item, and_(Item.kind == KIND, Item.id == cast(Question.qid, String)))
             .where(Question.room == office_room(), Question.status == "open", Task.status.not_in(CLOSED),
                    or_(Item.id.is_(None), due_again("state", now)))
             .order_by(Question.qid).limit(1).with_for_update(of=Question, skip_locked=True))
    query = query.outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(written, owner_text.text_of(written)).where(
        owner_text.settled(written, moment),
        or_(pm_engine.owner_turn(mark), Item.id.is_not(None)),  # a refused delivery is repeated here
        or_(~pm_engine.automatic(mark),
            silence_counts(moment, overdue=and_(Item.id.is_(None), pm_engine.overdue(moment)))))
    async with get_session() as db:
        jira = await in_jira(db)
        found = (await db.execute(query.where(Question.qid.not_in(jira)))).first()
        if not found:
            return await _claim_reminder(db, jira) or await claim_incoming(db, now)
        question, task, claim, reply_id, advice_id, text = found
        if text is None and claim is None and owner_text.pm_writes(question, task):
            await _new_receipt(db, question.qid, owner_text.KIND, owner_text.wanted(question, moment))
            return None
        if text is None and claim is None and owner_text.advocate_writes(question, task):
            # PM does not write: the Advocate puts the question into plain words before the owner reads it.
            await _new_receipt(db, question.qid, owner_text.KIND,
                               owner_text.wanted(question, moment, owner_text.ADVOCATE))
            return None
        if claim is None:
            claim = await _new_receipt(db, question.qid)
        elif not await _unchanged(db, claim):
            return None
        if claim is None:
            return None
        kept = carried(claim)
        claim.body = {"room": question.room, "task_id": question.task_id, "state": "sending",
                      "at": now, "attempts": claim.body.get("attempts", 0),
                      **kept}
        reminded = REMINDED in kept
        return await _compose(db, question, task, claim, text, reminder=reminded,
                              repeat=REPEATED in kept and not reminded,
                              reason=await curator_words(db, reply_id, advice_id))


async def _claim_reminder(db: AsyncSession, jira: list[int]) -> Delivery | None:
    """Self-pickup projects: one more message a day after the question was sent to the owner."""
    now, mark, written = utc_naive_now(), aliased(Item), aliased(Item)
    found = (await db.execute(
        select(Question, Task, Item, written)
        .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
        .join(Item, and_(Item.kind == KIND, Item.id == cast(Question.qid, String)))
        .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(written, owner_text.text_of(written))
        .where(or_(~pm_engine.automatic(mark), silence_counts(now)), Question.room == office_room(), Question.status == "open", Task.status.not_in(CLOSED),
               Question.qid.not_in(jira), in_self_pickup(Task.project), Item.body["at"].as_string() <= (now - REMIND_AFTER).isoformat(),
               Item.body["state"].as_string().in_(("sent", "unknown")), Item.body[REMINDED].as_string().is_(None))
        .order_by(Question.qid).limit(1).with_for_update(of=Question, skip_locked=True))).first()
    if not found:
        return None
    question, task, claim, text = found
    if not await _unchanged(db, claim):
        return None
    # Marked before sending, so an unknown outcome never makes a second reminder.
    claim.body = {**claim.body, REMINDED: now.isoformat(), "attempts": 0}
    return await _compose(db, question, task, claim, text, reminder=True)


async def _compose(db: AsyncSession, question: Question, task: Task, claim: Item, text: Item | None, *,
                   reminder: bool, reason: str = "", repeat: bool = False) -> Delivery:
    body = question_body(question, task.title, written=owner_text.ready(text), reminder=reminder, reason=reason, repeat=repeat)
    original = await task_original_link(db, question.room, question.task_id, task.refs)
    number = await task_number(db, question.room, question.task_id)
    html, plain, visible = numbered_message(body, question.room, question.task_id, number, original, question=True)
    return reserve(claim, plain, html=html, visible=visible)


async def send_next(send: Send, owner: int, bot: int) -> bool:
    if not owner or not bot:
        return False
    try:
        failed: set[int] = set()
        for _ in range(ROUTED_PER_PASS):
            if not await route_next(utc_naive_now(), failed):
                break
    except Exception as exc:  # a fault here must not stop the questions that are for the owner
        log.warning("Office question handoff failed: %s", type(exc).__name__)
    try:
        await settle_unclear(utc_naive_now())
    except Exception as exc:
        log.warning("Office receipts check failed: %s", type(exc).__name__)
        return False
    try:
        await advocate_text.write_next(utc_naive_now())
    except Exception as exc:  # the question then goes out in its own words after `owner_text.WAIT`
        log.warning("Advocate text failed: %s", type(exc).__name__)
    row = await _claim()
    if row is None:
        return False
    kind, qid, body, html = row
    try:
        receipt = await send(html or escape(body, quote=False), body)
    except Exception as exc:
        log.warning("Office question #%s delivery failed: %s", qid, type(exc).__name__)
        await settle(kind, qid, owner, bot, None, exc)
    else:
        await settle(kind, qid, owner, bot, receipt, None)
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
    async def write(db: AsyncSession) -> str | None:
        # Postgres may cancel this transaction in a deadlock with the delivery of a card: `run_transaction` repeats
        # all of it in a new session. `record_reply` writes only rows of the database, so a repeat adds nothing twice.
        link = await db.get(Item, (REPLY, key), with_for_update=True)
        return await record_reply(db, link, key, incoming, text)

    return await run_transaction(write)


async def handle_reply(message: Message, owner: int, bot: int) -> bool:
    if not owner or not message.from_user or message.from_user.id != owner:
        return False
    original = message.reply_to_message
    if (not original or not original.from_user or original.from_user.id != bot
            or message.chat.type != "private" or message.chat.id != owner or original.chat.id != owner):
        return False
    key = f"{owner}:{bot}:{original.message_id}"
    try:
        await recover(key, original.text or "")
        result = await _answer(key, message.message_id, message.text or "")
    except Exception as exc:
        log.warning("Office reply failed: %s", type(exc).__name__)
        result = "Не удалось проверить ответ. Повторите его сообщением в ответ на вопрос."
    if result is None:
        if not (original.text or "").startswith((HEADER, INCOMING, "Gmail\n", "Telegram\n", "WhatsApp\n", "Zalo\n")):
            return False
        # Telegram may deliver a reply before the sender has committed its receipt.
        result = "Не удалось связать ответ с вопросом. Ответьте в Пульте."
    if result:
        await message.reply(result, parse_mode=None)
    return True
