"""What happens to a "clarify" verdict about a message of a business project.

Bank and card operations reach the Financier on their own. A message without an operation is information of the
project, so the owner is not asked about it. When a matching posting comes later, the message is reviewed again.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_money import EventMoneyRow as Money
from vera_shared.inbox import business
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.clarification import request_clarification
from vera_shared.inbox.policy import Policy, verified_projects
from vera_shared.timeutil import utc_naive_now

from dashboard.console.finance import scope
from dashboard.console.financier import deps_ledger
from dashboard.console.financier.deps import Unavailable, naive
from dashboard.console.financier.event_queue import KIND, NO_OPERATION
from dashboard.console.inbox.store import RECEIPT
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
REASON = "Нет связанной операции, вопрос не задан"
CARD_NOTE = "Финансовый вопрос не задан, в сообщении есть поручение или проблема."
MATCH = timedelta(days=3)  # the same window as the receipt matching
THREAD = timedelta(days=7)
Row = dict[str, Any]


async def _matching(refs: set[str], money: list[Row]) -> dict[int, int] | Unavailable:
    """Event -> the first posting with the same sum and currency within `MATCH` of it."""
    found = await deps_ledger.with_amounts(refs, {abs(m["amount"]) for m in money})
    if isinstance(found, Unavailable):
        return found
    result: dict[int, int] = {}
    for m in money:
        for tx in found:
            if (abs(tx["amount"]) == abs(m["amount"]) and str(tx["currency"]).upper() == str(m["currency"]).upper()
                    and abs(naive(tx["at"]) - naive(m["occurred_at"])) <= MATCH):
                result.setdefault(m["event_id"], tx["id"])
    return result


async def reopen_matched(refs: set[str]) -> int:
    """A statement came after the message: mark the closed review with the posting, and the pass reviews it again."""
    try:
        async with get_session() as db:
            money = [dict(m) for m in (await db.execute(
                select(Money.event_id, Money.amount, Money.currency, Money.occurred_at)
                .join(Doc, Doc.id == cast(Money.event_id, String))
                .where(Doc.kind == KIND, Doc.body["decision"].as_string() == NO_OPERATION,
                       Doc.body["operation"].as_string().is_(None)).order_by(Money.id))).mappings()]
        found = await _matching(refs, money) if money and refs else {}
    except Exception as exc:  # noqa: BLE001 — the rest of the pass goes on, the next one tries again
        log.warning("financier: late operations unavailable: %s", type(exc).__name__)
        return 0
    if isinstance(found, Unavailable):
        return 0
    count = 0
    for ident, tx_id in found.items():
        async with st.atomic(), st._use() as db:
            body = await repo.get_body(db, KIND, str(ident), lock=True) or {}
            if body.get("decision") == NO_OPERATION and not body.get("operation"):
                await repo.upsert(db, KIND, str(ident), {**body, "operation": tx_id})
                count += 1
    if count:
        log.info("financier: messages to review again after a late operation: %d", count)
    return count


async def _operation_possible(row: Row) -> bool:
    """A posting of the owner's accounts with the same sum and currency near the message. Unknown counts as yes."""
    try:
        refs = await scope.confirmed_refs()
        if not refs:
            return True
        found = await _matching(refs, [{**m, "event_id": row["event_id"]} for m in row["money"]])
        return isinstance(found, Unavailable) or bool(found)
    except Exception as exc:  # noqa: BLE001 — without the ledger the question stays
        log.warning("financier: operations unavailable: %s", type(exc).__name__)
        return True


async def _owner_in_thread(db: AsyncSession, event: Event) -> bool:
    """The owner answered this message in the chat, or it answers a message of the owner."""
    meta = event.metadata_ or {}
    chat, message, parent = meta.get("chat_id"), meta.get("msg_id"), meta.get("reply_to_msg_id")
    if not chat or not (message or parent):
        return False
    own = await db.scalars(select(Event.metadata_).where(
        Event.source == event.source, Event.account == event.account,
        Event.occurred_at.between(event.occurred_at - THREAD, event.occurred_at + THREAD),
        or_(Event.metadata_["direction"].as_string() == "sent", Event.metadata_["author_role"].as_string() == "self")))
    return any(str(m.get("chat_id")) == str(chat)
               and (message and m.get("reply_to_msg_id") == message or parent and m.get("msg_id") == parent)
               for m in own)


async def dropped(db: AsyncSession, row: Row, policy: Policy) -> Row | None:
    """The message when its finance question is not needed. Any doubt returns None, and the question is asked."""
    if row["project"] not in business.BUSINESS_PROJECTS or row["tx_id"] is not None or not policy.allowed:
        return None
    event = await db.get(Event, row["event_id"])
    if event is None:
        return None
    asked = await db.get(Doc, (QUESTION, str(event.id)))
    message = {"id": event.id, "source": event.source, "account": event.account, "meta": event.metadata_ or {},
               "nature": event.nature, "triage": event.triage_metadata or {}, "status": event.triage_status,
               "content": event.content_text, "owner_answer": asked.body.get("answer") if asked else None}
    choice = (await verified_projects([message], db)).get(event.id)
    if (choice is None or choice.project != row["project"] or business.concerns_owner(message, choice)
            or await business.operations(db, [event.id]) or await _owner_in_thread(db, event)
            or await _operation_possible(row)):
        return None
    return message


async def ask(db: AsyncSession, row: Row, reason: str) -> bool:
    """An operation that came later may need the question that was closed without an answer."""
    closed = await db.get(Doc, (QUESTION, str(row["event_id"])), with_for_update=True)
    if closed and closed.body.get("status") == "resolved" and closed.body.get("closed_by") == NO_OPERATION:
        await db.delete(closed)
        await db.flush()
    return await request_clarification(db, row["event_id"], reason, project=row["project"])


async def hand_to_project(message: Row) -> str | None:
    """A task or a problem hidden by the finance decision gets an ordinary card of its project."""
    from fastapi import HTTPException

    from dashboard.console.inbox import dispatch

    try:
        made = await dispatch.enqueue(message["id"], "ops", automatic=True, note=CARD_NOTE)
    except HTTPException as exc:
        log.warning("financier: project card refused: %s", exc.status_code)
        return None
    key = str(message["id"])
    if receipt := await st.find(RECEIPT, key):
        await st.put(RECEIPT, key, {**receipt, "reaction": "assign", "dispatcher_reaction": "assign"})
    return made["task_id"]


async def settle(db: AsyncSession, row: Row, policy: Policy, reason: str) -> Row:
    """Fields of the saved review for a "clarify" verdict. Caller holds the Studio transaction."""
    message = await dropped(db, row, policy)
    card = row.get("card")
    if message and not card and business.needs_work(message):
        card = await hand_to_project(message)
        if not card:
            message = None
    if message is None:
        return {"decision": "clarify", "reason": reason, "waiting": await ask(db, row, reason)}
    return {"decision": NO_OPERATION, "reason": REASON, "unasked": reason, "waiting": False,
            **({"card": card} if card else {})}


async def close_question(db: AsyncSession, row: Row, policy: Policy, question: Doc, review: Row) -> Row | None:
    """The same rule for a question asked before. A task or a problem keeps it open: old cards are not mass-made."""
    message = await dropped(db, row, policy)
    if message is None or business.needs_work(message):
        return None
    question.body = {**question.body, "status": "resolved", "closed_by": NO_OPERATION}
    return {**review, "decision": NO_OPERATION, "reason": REASON, "unasked": review["reason"], "waiting": False,
            "at": utc_naive_now().isoformat()}
