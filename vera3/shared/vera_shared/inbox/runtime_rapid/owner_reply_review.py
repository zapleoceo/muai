"""Recheck an actual owner reply before reserving another question delivery."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.runtime_rapid import handover_card, handover_repeat, owner_reply
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now


async def hand_over(db: AsyncSession, question: Item, event: EventRow) -> bool:
    """The caller locks the delivery and checks source eligibility before this transition."""
    body = question.body
    if (question.kind != KIND or question.id != str(event.id)
            or body.get("event_id") != event.id or body.get("room") != office_room()
            or body.get("status") != "open" or body.get("owner_decision") is not True
            or body.get("delivery") not in ("pending", "rejected", "unknown")):
        return False
    row = {"id": event.id, "source": event.source, "account": event.account,
           "meta": event.metadata_ or {}, "triage": event.triage_metadata or {},
           "content": event.content_text}
    reply = await owner_reply.find(db, row)
    if reply is None:
        return False
    result = {"importance": event.importance or 0, "question": body.get("question"),
              "project": body.get("project"), "_owner_reply_event": reply}
    repeat = await handover_repeat.open_repeat(db, row)
    task = (repeat.task_id if repeat is not None else
            await handover_card.open_card(db, row, result, handover_card.OWNER))
    if repeat is not None:
        repeat.updated_at = utc_naive_now()
    await record_event(
        db, room=office_room(), task_id=task, kind="metadata_updated",
        agent="office_dashboard", source_kind="service",
        text="Вопрос передан агенту для сверки исходящего ответа владельца. Дело не завершено.",
        data={"event_id": event.id, "owner_reply_event": reply, "question_state": "review"},
    )
    # Keep an uncertain attempt uncertain; the reply proves context, not bot delivery.
    kept = {key: value for key, value in body.items()
            if key not in ("retry_at", "repeat_at", "unasked")}
    question.body = {**kept, "status": "review", "task_id": task,
                     "owner_reply_event": reply,
                     "delivery": "unknown" if body.get("delivery") == "unknown" else "manual"}
    receipt = await db.get(Item, ("inbox_receipt", question.id), with_for_update=True)
    if receipt is not None:
        receipt.body = {**receipt.body, "decision": "action", "task_id": task, "review": False,
                        "reason": handover_card.reason(handover_card.OWNER),
                        **handover_card.marks(handover_card.OWNER)}
    return True
