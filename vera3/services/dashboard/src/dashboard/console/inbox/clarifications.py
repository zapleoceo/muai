"""Открытые вопросы по входящим до создания карточки, включая старые без отправки."""
from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND, answer_clarification
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.inbox import repo
from dashboard.console.inbox.policy import CHANNELS, SYSTEM, visible


async def pending() -> list[dict]:
    async with get_session() as db:
        rows = list(await db.scalars(select(Item.body).where(
            Item.kind == KIND, Item.body["room"].as_string() == office_room(),
            Item.body["status"].as_string() == "open",
        ).order_by(Item.body["at"].as_string(), Item.id)))
    if not rows:
        return []
    events = await repo.events(ids=[q["event_id"] for q in rows], sources=CHANNELS + SYSTEM)
    allowed = {event["id"] for event in events if visible(event)}
    return [{"event_id": str(body["event_id"]), "question": redact_view(body["question"]),
             "status": "open", "delivery": body.get("delivery"), "owner_signal": "question"}
            for body in rows if body["event_id"] in allowed]


async def answer(event_id: int, body: dict) -> dict:
    text = body.get("answer")
    if not isinstance(text, str) or not 0 < event_id < 2**63:
        raise HTTPException(422, "Нужны номер входящего и текст ответа")
    async with get_session() as db:
        event = await db.get(EventRow, event_id)
        if (not event or event.source not in CHANNELS + SYSTEM
                or not visible({"source": event.source, "meta": event.metadata_})):
            raise HTTPException(404, "Вопрос недоступен")
        try:
            accepted = await answer_clarification(db, event_id, text)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"accepted": accepted}
