"""One question per inbox event. The answer and the single requeue commit together."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

KIND = "inbox_clarification"


def _recent(event: EventRow, since: str | None, now: datetime) -> bool:
    if not since or event.occurred_at < now - timedelta(days=7):
        return False
    try:
        start = datetime.fromisoformat(since)
    except (ValueError, TypeError):
        return False
    if start.tzinfo:
        start = start.astimezone(UTC).replace(tzinfo=None)
    return event.received_at >= start


async def request_clarification(db: AsyncSession, event_id: int, question: str,
                                project: str | None = None, *, signal_group: str | None = None,
                                manual_only: bool = False) -> bool:
    """Keep the backlog visible without sending historical questions."""
    event = await db.get(EventRow, event_id, with_for_update=True)
    if not event or event.triage_status == "hidden" or not question.strip():
        return False
    key = str(event_id)
    existing = await db.get(Item, (KIND, key))
    if existing:
        return existing.body["status"] == "open"
    cutoff = await db.get(Item, ("inbox", "recovery"))
    now = utc_naive_now()
    recent = not manual_only and _recent(event, cutoff.body.get("since") if cutoff else None, now)
    related = None
    if recent and signal_group:
        # Dispatcher callers hold the cross-process Studio lock. Only coalesce
        # delivery, never the question row or its event-specific answer.
        related = await db.scalar(select(Item.id).where(
            Item.kind == KIND, Item.body["room"].as_string() == office_room(),
            Item.body["status"].as_string() == "open",
            Item.body["signal_group"].as_string() == signal_group,
            Item.body["at"].as_string() >= (now - timedelta(days=1)).isoformat(),
            Item.body["delivery"].as_string() != "manual",
        ).order_by(Item.body["at"].as_string()).limit(1))
    db.add(Item(kind=KIND, id=key, body={
        "event_id": event_id, "room": office_room(), "status": "open",
        "at": now.isoformat(), "project": project, "question": redact_view(question.strip())[:3000],
        "delivery": "pending" if recent and not related else "manual",
        **({"signal_group": signal_group} if signal_group else {}),
        **({"grouped_with": related} if related else {}),
    }))
    await db.flush()
    return True


async def owner_answer(event_id: int) -> str | None:
    """Read only this event's answer for its next dispatch attempt."""
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(event_id)))
        return item.body.get("answer") if item and item.body["room"] == office_room() else None


async def answer_clarification(db: AsyncSession, event_id: int, text: str) -> bool:
    """First answer wins across Telegram, the panel and different retries."""
    from vera_shared.inbox.policy import record_answer

    text = text.strip()
    if not 1 <= len(text) <= 8000:
        raise ValueError("Нужен ответ длиной от 1 до 8000 символов")
    key = str(event_id)
    # Same lock order as rapid._commit. No external call while holding these locks.
    job = await db.get(Item, ("inbox_job", key), with_for_update=True)
    event = await db.get(EventRow, event_id, with_for_update=True)
    item = await db.get(Item, (KIND, key), with_for_update=True, populate_existing=True)
    if not item or item.body["room"] != office_room() or not event or event.triage_status == "hidden":
        raise ValueError("Вопрос недоступен")
    if item.body["status"] != "open":
        return False
    now = utc_naive_now().isoformat(timespec="microseconds")
    body = item.body
    project = await record_answer(db, event_id, body.get("project"), text, body["question"])
    item.body = {**body, "status": "answered", "answer": text, "answered_at": now,
                 "project": project or body.get("project")}
    if not job:
        job = Item(kind="inbox_job", id=key, body={"id": key, "at": now})
        db.add(job)
    job.body = {**job.body, "state": "queued", "due": now, "clarification": True}
    job.body.pop("fence", None)
    receipt = await db.get(Item, ("inbox_receipt", key), with_for_update=True)
    if receipt:
        receipt.body = {**receipt.body, "decision": "pending", "review": False,
                        "clarification": True, "reason": "Ответ получен, продолжаю разбор"}
    await db.flush()
    return True
