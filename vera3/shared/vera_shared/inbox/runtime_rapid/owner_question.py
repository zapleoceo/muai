"""Deliver a confirmed owner choice through the existing inbox question queue."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import (
    decision_context,
    request_clarification,
    telegram_allowed,
)
from vera_shared.inbox.policy import confidence_threshold
from vera_shared.inbox.read_policy import Row
from vera_shared.ingest.envelope import parse_content
from vera_shared.office import decision_kind
from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now


async def enqueue(db: AsyncSession, row: Row, result: Row) -> bool:
    """False keeps ordinary private handover, including a refused delivery channel."""
    from vera_shared.inbox.routing_gate import _delivery, current

    audit = result.get("_dispatcher") or {}
    confidence = audit.get("confidence")
    question = result.get("question")
    if (
        row.get("owner_answer")
        or result.get("_verify_answer")
        or result.get("low_confidence")
        or result.get("doubts")
        or result.get("owner_decision") is not True
        or not decision_kind.for_owner([result.get("matter")])
        or audit.get("reaction") != "needs_owner"
        or not str(audit.get("by") or "").startswith("queue:")
        or type(confidence) not in (int, float)
        or not confidence_threshold() <= confidence <= 1
        or audit.get("agent_instruction")
        or not isinstance(question, str)
        or not parse_content(row.get("content") or "").body.strip()
    ):
        return False
    delivery = _delivery(row, {**result, "route": "ask", "review": False}, question)
    if not delivery or not decision_context(delivery.get("owner_context"), question):
        return False
    if not await current(db, row, result):
        return False
    event = await db.get(EventRow, row["id"])
    if not event:
        return False
    if not await telegram_allowed(
        db, event, question, result.get("project"), utc_naive_now()
    ):
        result["_owner_question_unavailable"] = True
        return False
    queued = await request_clarification(
        db,
        row["id"],
        question,
        project=result.get("project"),
        required=True,
        owner_decision=True,
        matter=result.get("matter"),
        **delivery,
    )
    if queued:
        result["_owner_question_queued"] = True
    return queued


async def escalate(db: AsyncSession, task: str) -> None:
    """Use addressed Office messages so a refused channel never waits for assignment."""
    for recipient in ("dot", "claude-duet"):
        await add_message(
            db, room=office_room(), message_id=f"owner-choice-unavailable-{task}-{recipient}",
            task_id=task, from_agent="office_dashboard", to_agent=recipient,
            status="request", body="Конкретный вопрос владельцу не поставлен в доставку Telegram. "
            "Возьмите приватную карточку сами, не ожидая назначения. Сначала проверьте квитанцию и ответ. "
            "Не повторяйте отправку с неизвестным исходом; недоставленный вопрос передайте разрешённым каналом.",
        )


async def rejected(db: AsyncSession, question: Item) -> bool:
    """A definite Telegram refusal hands the same source to its private coordinators."""
    from vera_shared.inbox.runtime_rapid import handover

    ident = question.body.get("event_id")
    if (question.body.get("status") != "open" or question.body.get("owner_decision") is not True
            or question.body.get("room") != office_room() or type(ident) is not int):
        return False
    event = await db.get(EventRow, ident, with_for_update=True)
    if event is None or event.triage_status == "hidden" or event.project in handover.JIRA_ONLY:
        return False
    row = {"id": event.id, "source": event.source}
    result = {"question": question.body.get("question"), "project": question.body.get("project"),
              "matter": question.body.get("matter"), "importance": event.importance or 0,
              "_owner_question_unavailable": True}
    task = await handover.open_card(db, row, result, handover.OWNER)
    question.body = {**{key: value for key, value in question.body.items()
                       if key not in {"retry_at", "repeat_at"}}, "delivery": "manual", "unasked": True}
    receipt = await db.get(Item, ("inbox_receipt", str(event.id)), with_for_update=True)
    if receipt is not None:
        receipt.body = {**receipt.body, "decision": "action", "task_id": task, "review": False,
                        "reason": handover.reason(handover.OWNER), **handover.marks(handover.OWNER)}
    return True
