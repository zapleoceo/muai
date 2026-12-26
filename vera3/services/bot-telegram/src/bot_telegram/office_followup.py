"""Уточнения владельца по точной квитанции доставки Офиса, без поиска по тексту."""
from __future__ import annotations

import hashlib

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.clarification import KIND, answer_clarification
from vera_shared.inbox.new_answer import told
from vera_shared.office.answer_rule import is_agent
from vera_shared.office.intake_common import office_room
from vera_shared.owner_mail import box
from vera_shared.redact_view import redact_view
from vera_shared.room import messages, questions
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

UPDATE = "office_tg_update"


async def _notice(db: AsyncSession, mid: int) -> str | None:
    if mail := await box.by_message(db, mid):
        return mail[1].get("task_id")
    if office_room() != "main" or db.get_bind().dialect.name != "postgresql":
        return None
    if not await db.scalar(text("SELECT to_regclass('office_notice') IS NOT NULL")):
        return None
    return await db.scalar(text("""
        SELECT n.task_id FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
        WHERE n.message_id=:mid AND n.state='sent' AND e.task_id=n.task_id
          AND e.room='main' AND e.kind='done'
    """), {"mid": mid})


async def _by_agent(db: AsyncSession, question: Question) -> bool:
    """The last answer is by an agent. The owner's reply replaces it, even an acked one (`answer_rule`)."""
    return question.status in ("answered", "acked") and is_agent(await db.scalar(
        select(Answer.answered_by).where(Answer.qid == question.qid).order_by(Answer.id.desc()).limit(1)))


async def record_reply(db: AsyncSession, link: Item | None, key: str, incoming: int, body: str) -> str | None:
    mid = key.rsplit(":", 1)[1]
    room = office_room()
    if link and "event_id" in link.body:
        if link.body["room"] != room:
            return "Вопрос недоступен в этом Офисе."
        if link.body.get("answer_message_id") == incoming:
            return ""
        if not await answer_clarification(db, link.body["event_id"], body):
            return "Ответ уже записан. Повторный разбор не требуется."
        link.body = {**link.body, "answer_message_id": incoming}
        asked = await db.get(Item, (KIND, str(link.body["event_id"])))
        return told(asked.body if asked else None) or "Ответ записан. Продолжаю разбор исходного обращения."
    task_id = link.body["task_id"] if link else await _notice(db, int(mid))
    if not task_id:
        return None
    if link and link.body["room"] != room:
        return "Карточка недоступна в этом Офисе."
    task = await db.get(Task, (room, task_id), with_for_update=True)
    if not task or task.status == "cancelled" or await attestation_for(db, room, task_id):
        return "Карточка недоступна для уточнений."
    digest = hashlib.sha256(f"{key}:{incoming}".encode()).hexdigest()
    if await db.get(Item, (UPDATE, digest)) or (link and link.body.get("answer_message_id") == incoming):
        return ""
    qid = link.body["qid"] if link else None
    question = await db.get(Question, qid, with_for_update=True) if qid else None
    if link and (not question or question.room != room or question.task_id != task_id
                 or question.status == "withdrawn"):
        return "Вопрос отозван или недоступен. Запись не изменена."
    receipt = {"room": room, "task_id": task_id, "qid": qid, "at": utc_naive_now().isoformat(),
               "reply_to_msg_id": int(mid)}
    if question and task.status != "done" and (question.status == "open" or (
            question.status == "answered" and link.body.get("answer_message_id")) or await _by_agent(db, question)):
        await questions.answer(room=room, task_id=task_id, qid=qid, text=body, s=db)
        if not link.body.get("answer_message_id"):
            link.body = {**link.body, "answer_message_id": incoming}
        reason = f"Ответ на вопрос №{qid} записан в карточку {task_id} и передан исполнителю."
    else:
        # История дополнена без перезаписи ответа с пульта, изменения статуса или новой аренды.
        await messages.add_message(db, room=room, message_id="tg-followup-" + digest,
                                   from_agent="owner", task_id=task_id, status="info",
                                   to_agent=task.lease_holder or (question.asked_by if question else None),
                                   in_reply_to=questions.question_message_id(qid) if qid else None,
                                   body="Уточнение владельца к " + (f"вопросу №{qid}" if qid else "итогу")
                                   + "\n" + redact_view(body))
        reason = f"Уточнение добавлено в {task_id}. Исходная запись не изменена."
        if task.status == "done":
            reason += " Карточка закрыта. Для новой работы напишите отдельное поручение."
    db.add(Item(kind=UPDATE, id=digest, body={**receipt, "reason": reason}))
    return reason
