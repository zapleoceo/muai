"""Открытые вопросы по входящим до создания карточки, включая старые без отправки."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.tx_retry import TransactionCancelled, run_transaction
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    answer_fields,
)
from vera_shared.inbox.new_answer import told
from vera_shared.inbox.read_policy import (
    CHANNELS,
    SYSTEM,
    classify,
    veranda_mail,
    visible,
)
from vera_shared.inbox.runtime_rapid import revisit_match, revisits
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.inbox.question_groups import _signal_group
from dashboard.console.project_filter import DisplayScope

REFUSED_BUSY = ("Ответ не записан: база данных занята другой операцией по этому вопросу. "
                "Текст остался в поле, нажмите «Ответить в Пульте» ещё раз.")


async def pending(scope: DisplayScope | None = None, chats: set[str] | None = None, *,
                  ids: list[int] | None = None) -> list[dict]:
    query = select(Item.body).where(Item.kind == KIND, Item.body["room"].as_string() == office_room(),
                                    Item.body["status"].as_string() == "open")
    if ids is not None:
        if not ids:
            return []
        query = query.where(Item.id.in_([str(ident) for ident in ids]))
    async with get_session() as db:
        rows = list(await db.scalars(query.order_by(Item.body["at"].as_string(), Item.id)))
    if not rows:
        return []
    events = await repo.events(ids=[q["event_id"] for q in rows], sources=CHANNELS + SYSTEM)
    allowed = set()
    for event in events:
        if not visible(event):
            continue
        if scope:
            work = classify(event, chats or set())[0] == "work"
            project = "veranda" if not work and veranda_mail(event) else event["project"]
            if not scope.matches(project, work=work):
                continue
        allowed.add(event["id"])
    indexed = {event["id"]: event for event in events}
    return [{"event_id": str(body["event_id"]), "question": redact_view(body["question"]),
             **revisits.preview(indexed[body["event_id"]], body, chats or set()),
             "signal_group": _signal_group(body, indexed[body["event_id"]]),
             "status": "open", "delivery": body.get("delivery"), "owner_signal": "question"}
            for body in rows if body["event_id"] in allowed]


async def by_agents(ids: list[str]) -> dict[str, dict]:
    """Questions closed by an agent. The owner may answer them otherwise."""
    async with get_session() as db:
        rows = list(await db.scalars(select(Item.body).where(
            Item.kind == KIND, Item.id.in_(ids), Item.body["room"].as_string() == office_room(),
            Item.body["status"].as_string() == "answered"))) if ids else []
    given = [(body, answer_fields(body)) for body in rows]
    return {str(body["event_id"]): {"by": said["answer_agent"], "question": redact_view(body["question"]),
                                    "answer": redact_view(said["owner_answer"])}
            for body, said in given if said["answer_agent"]}


async def answer(event_id: int, body: dict) -> dict:
    text = body.get("answer")
    if not isinstance(text, str) or not 0 < event_id < 2**63:
        raise HTTPException(422, "Нужны номер входящего и текст ответа")
    requested = revisit_match.intent(text, body.get("revisit") is True)

    async def write(db: AsyncSession) -> dict:
        # Postgres may cancel this transaction in a deadlock with the delivery of the card: `run_transaction` repeats
        # all of it in a new session. Only rows of the database are written here, so a repeat adds nothing twice.
        event = await db.get(EventRow, event_id)
        if (not event or event.source not in CHANNELS + SYSTEM
                or not visible({"source": event.source, "meta": event.metadata_})):
            raise HTTPException(404, "Вопрос недоступен")
        try:
            accepted = await answer_clarification(db, event_id, text)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        question = await db.get(Item, (KIND, str(event_id))) if accepted else None
        note = told(question.body) if question else None
        where = {"told": note} if note else {}
        if requested and accepted:
            count = await revisits.schedule(db, event_id)
            return {"accepted": True, "revisit_requested": True, "revisiting": count, **where}
        return {"accepted": accepted, **where}

    try:
        return await run_transaction(write)
    except TransactionCancelled as exc:
        raise HTTPException(503, REFUSED_BUSY) from exc
