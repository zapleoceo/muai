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
from vera_shared.inbox.policy import Policy, ProjectChoice, verified_projects
from vera_shared.timeutil import utc_naive_now

from dashboard.console.finance import scope
from dashboard.console.financier import deps_ledger, statement_coverage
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
CARD_AGE = timedelta(days=7)  # an older message keeps the question, so a backlog never becomes a pile of cards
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


async def _operation_possible(row: Row, *, statements: bool = True) -> bool:
    """A posting of the owner's accounts with the same sum and currency near the message. Unknown counts as yes.

    Without a sum nothing can match, so even a complete statement would prove nothing and is not asked for.
    `statements=False` looks only for the posting itself: a later statement reopens the message.
    """
    try:
        refs = await scope.confirmed_refs()
        if not refs:
            return True
        if not row["money"]:
            return False
        days = [naive(m["occurred_at"]) for m in row["money"]]
        if statements and (missing := await statement_coverage.gaps(
                refs, min(days) - MATCH, max(days) + MATCH, utc_naive_now())):
            log.info("financier: statements not read in full: %s", ", ".join(missing))
            return True
        found = await _matching(refs, [{**m, "event_id": row["event_id"]} for m in row["money"]])
        return isinstance(found, Unavailable) or bool(found)
    except Exception as exc:  # noqa: BLE001 — without the ledger the question stays
        log.warning("financier: operations unavailable: %s", type(exc).__name__)
        return True


def _same_id(left: Any, right: Any) -> bool:
    """Sources store message ids as numbers and as strings."""
    return left not in (None, "") and right not in (None, "") and str(left).strip() == str(right).strip()


async def _owner_in_thread(db: AsyncSession, event: Event) -> bool:
    """The owner answered this message in the chat, or it answers a message of the owner."""
    meta = event.metadata_ or {}
    chat, message, parent = meta.get("chat_id"), meta.get("msg_id"), meta.get("reply_to_msg_id")
    if not chat or not (message or parent):
        return False
    own = await db.scalars(select(Event.metadata_).where(
        Event.source == event.source, Event.account == event.account,
        Event.occurred_at.between(event.occurred_at - THREAD, event.occurred_at + THREAD),
        or_(Event.metadata_["direction"].as_string().in_(("sent", "outgoing")), Event.metadata_["author_role"].as_string() == "self")))
    return any(_same_id(m.get("chat_id"), chat)
               and (_same_id(m.get("reply_to_msg_id"), message) or _same_id(m.get("msg_id"), parent))
               for m in own)


async def _read(db: AsyncSession, row: Row) -> tuple[Row, ProjectChoice] | None:
    """A message of a business project with nothing for the owner by its links and thread.

    `staff` marks one from the staff report chat. Where it came from and who wrote it decide there, not the receipt.
    """
    event = await db.get(Event, row["event_id"]) if row["tx_id"] is None else None
    if event is None:
        return None
    asked = await db.get(Doc, (QUESTION, str(event.id)))
    message = {"id": event.id, "at": event.occurred_at, "source": event.source, "account": event.account, "meta": event.metadata_ or {},
               "nature": event.nature, "triage": event.triage_metadata or {}, "status": event.triage_status,
               "content": event.content_text, "owner_answer": asked.body.get("answer") if asked else None}
    choice = (await verified_projects([message], db)).get(event.id)
    if (choice is None or choice.project not in business.BUSINESS_PROJECTS
            or await business.operations(db, [event.id]) or await _owner_in_thread(db, event)):
        return None
    message["staff"] = bool(await business.staff_messages(db, [message], {event.id: choice}))
    if message["staff"] and (row.get("operation") or business.for_owner(message)):
        return None
    return message, choice


async def staff_report(row: Row) -> bool:
    """Settled by code: the model is not asked about a message of the staff report chat without an operation."""
    async with get_session() as db:
        found = await _read(db, row)
    return bool(found and found[0]["staff"])


async def dropped(db: AsyncSession, row: Row, policy: Policy) -> Row | None:
    """The message when its finance question is not needed. Any doubt returns None, and the question is asked."""
    found = await _read(db, row)
    if found is None:
        return None
    message, choice = found
    if not message["staff"] and (
            choice.project != row["project"] or not policy.allowed or business.concerns_owner(message, choice)
            or not row["money"] and business.names_sum(message) or await _operation_possible(row)):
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
    """A request or a problem hidden by the finance decision gets a card of its project. None: no card with a receipt.

    The Office saves the card in its own transaction under a fixed id, so a repeated call finds the same card.
    """
    from dashboard.console.inbox import dispatch

    key = str(message["id"])
    try:
        card = (await dispatch.enqueue(message["id"], "ops", automatic=True, note=CARD_NOTE))["task_id"]
        receipt = await st.find(RECEIPT, key)
        if not card or not receipt or receipt.get("task_id") != card:
            raise LookupError("no receipt of the card")
        await st.put(RECEIPT, key, {**receipt, "reaction": "assign", "dispatcher_reaction": "assign"})
        return str(card)
    except Exception as exc:  # noqa: BLE001 — without a card the question stays
        log.warning("financier: project card refused: %s", type(exc).__name__)
        return None


async def _card(message: Row) -> str | None:
    """A card for a recent message only, so old messages never become a pile of cards."""
    return await hand_to_project(message) if utc_naive_now() - naive(message["at"]) <= CARD_AGE else None


async def settle(db: AsyncSession, row: Row, policy: Policy, reason: str) -> Row:
    """Fields of the saved review for a "clarify" verdict. Caller holds the Studio transaction."""
    message = await dropped(db, row, policy)
    card = row.get("card")
    if message and not card and business.needs_work(message):
        card = await _card(message)
        if not card:
            message = None
    if message is None:
        return {"decision": "clarify", "reason": reason, "waiting": await ask(db, row, reason)}
    return {"decision": NO_OPERATION, "reason": REASON, "unasked": reason, "waiting": False,
            **({"card": card} if card else {})}


async def close_question(db: AsyncSession, row: Row, policy: Policy, question: Doc, review: Row) -> Row | None:
    """The same rule for a question asked before. A task or a problem keeps it open: old cards are not mass-made.

    Only a recent request of the staff report chat becomes a card here, and a known posting keeps the question.
    """
    message = await dropped(db, row, policy)
    if message is None or message["staff"] and row["money"] and await _operation_possible(row, statements=False):
        return None
    card = row.get("card")
    if business.needs_work(message) and not card:
        card = await _card(message) if message["staff"] else None
        if not card:
            return None
    question.body = {**question.body, "status": "resolved", "closed_by": NO_OPERATION}
    return {**review, "decision": NO_OPERATION, "reason": REASON, "unasked": review["reason"], "waiting": False,
            "at": utc_naive_now().isoformat(), **({"card": card} if card else {})}
