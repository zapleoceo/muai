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
from vera_shared.inbox import business
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.clarification import answer_fields, request_clarification
from vera_shared.inbox.policy import Policy, ProjectChoice, verified_projects
from vera_shared.inbox.receipt_store import RECEIPT
from vera_shared.timeutil import utc_naive_now

from dashboard.console.finance import scope
from dashboard.console.financier import (
    late_messages,
    media_wait,
    owner_evidence,
    statement_coverage,
)
from dashboard.console.financier.deps import naive
from dashboard.console.financier.event_queue import (
    KIND,
    NO_OPERATION,
    terminal_question,
    without_financial_evidence,
)
from dashboard.console.financier.owner_evidence import MATCH
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
REASON = "Нет связанной операции, вопрос не задан"
CLOSED_REASON = "Вопрос завершён; подтверждённых финансовых данных для учёта нет"
CARD_NOTE = "Финансовый вопрос не задан, в сообщении есть поручение или проблема."
THREAD = timedelta(days=7)
LATE = timedelta(days=45)  # how long a closed message without a stored sum waits for a posting
CARD_AGE = timedelta(days=7)  # an older message keeps the question, so a backlog never becomes a pile of cards
SETTLED = (NO_OPERATION, *media_wait.REASONS)  # no question was asked, a posting reviews the message again
Row = dict[str, Any]


async def reopen_matched(refs: set[str]) -> int:
    """A statement came after the message: mark the closed review with the posting, and the pass reviews it again."""
    if not refs:
        return 0
    try:
        async with get_session() as db:
            messages = await late_messages.candidates(db, SETTLED, utc_naive_now() - LATE)
        found = await owner_evidence.matched(refs, messages.values()) if messages else {}
    except Exception as exc:  # noqa: BLE001 — the rest of the pass goes on, the next one tries again
        log.warning("financier: late operations unavailable: %s", type(exc).__name__)
        return 0
    count = 0
    for ident, tx_id in found.items():
        async with st.atomic(), st._use() as db:
            body = await repo.get_body(db, KIND, str(ident), lock=True) or {}
            if body.get("decision") in SETTLED and not body.get("operation"):
                await repo.upsert(db, KIND, str(ident), {**body, "operation": tx_id})
                count += 1
    if count:
        log.info("financier: messages to review again after a late operation: %d", count)
    return count


async def _operation_possible(row: Row) -> bool:
    """A posting of the owner's accounts with the same sum and currency near the message. Unknown counts as yes.

    Without a sum nothing can match, so even a complete statement would prove nothing and is not asked for.
    """
    try:
        refs = await scope.confirmed_refs()
        if not refs:
            return True
        if not row["money"]:
            return False
        days = [naive(m["occurred_at"]) for m in row["money"]]
        if missing := await statement_coverage.gaps(refs, min(days) - MATCH, max(days) + MATCH, utc_naive_now()):
            log.info("financier: statements not read in full: %s", ", ".join(missing))
            return True
        found = await owner_evidence.same_sum(refs, [{**m, "event_id": row["event_id"]} for m in row["money"]])
        return bool(found)
    except Exception as exc:  # noqa: BLE001 — without the ledger the question stays
        log.warning("financier: operations unavailable: %s", type(exc).__name__)
        return True


async def _posting(row: Row, message: Row) -> int | None:
    """The posting that already matches. A missing statement is no obstacle: it reopens the message later.

    Without the ledger or a confirmed account this fails, so the review is repeated: nothing is closed, nobody is asked.
    """
    refs = await scope.confirmed_refs()
    if not refs:
        raise LookupError("no ledger")
    return (await owner_evidence.matched(refs, [{**message, "money": row["money"]}])).get(message["id"])


async def _posted(row: Row, message: Row) -> bool:
    try:
        return await _posting(row, message) is not None
    except Exception as exc:  # noqa: BLE001 — without the ledger an open question stays
        log.warning("financier: operations unavailable: %s", type(exc).__name__)
        return True


def _same_id(left: Any, right: Any) -> bool:
    """Sources store message ids as numbers and as strings."""
    return left not in (None, "") and right not in (None, "") and str(left).strip() == str(right).strip()


async def _owner_in_thread(db: AsyncSession, event: Event) -> bool:
    """The owner answered this message, or it answers the owner or a message that waits for him."""
    meta = event.metadata_ or {}
    chat, message, parent = meta.get("chat_id"), meta.get("msg_id"), meta.get("reply_to_msg_id")
    if not chat or not (message or parent):
        return False
    own = await db.scalars(select(Event.metadata_).where(
        Event.source == event.source, Event.account == event.account,
        Event.occurred_at.between(event.occurred_at - THREAD, event.occurred_at + THREAD),
        or_(Event.metadata_["direction"].as_string().in_(("sent", "outgoing")), Event.metadata_["author_role"].as_string() == "self")))
    if any(_same_id(m.get("chat_id"), chat)
           and (_same_id(m.get("reply_to_msg_id"), message) or _same_id(m.get("msg_id"), parent)) for m in own):
        return True
    if not parent:
        return False
    # Numbers and strings again, so both sides are compared as text.
    above = await db.execute(select(Event.id, Event.content_text, Event.metadata_, Doc.body).outerjoin(
        Doc, (Doc.kind == QUESTION) & (Doc.id == cast(Event.id, String))).where(
        Event.source == event.source, Event.account == event.account, Event.id != event.id,
        Event.occurred_at.between(event.occurred_at - THREAD, event.occurred_at + THREAD),
        cast(Event.metadata_["msg_id"].as_string(), String) == str(parent)))
    return any(_same_id((m or {}).get("chat_id"), chat)
               and ((question or {}).get("status") == "open" or business.for_owner({"content": content}))
               for _, content, m, question in above)


async def _read(db: AsyncSession, row: Row) -> tuple[Row, ProjectChoice] | None:
    """A message of a business project with nothing for the owner by its links and thread.

    `staff` marks one from the staff report chat. Where it came from and who wrote it decide there, not the receipt.
    """
    event = await db.get(Event, row["event_id"]) if row.get("business") and row["tx_id"] is None else None
    if event is None:
        return None
    asked = await db.get(Doc, (QUESTION, str(event.id)))
    message = {"id": event.id, "at": event.occurred_at, "source": event.source, "account": event.account, "meta": event.metadata_ or {},
               "nature": event.nature, "triage": event.triage_metadata or {}, "status": event.triage_status,
               "content": event.content_text, **answer_fields(asked.body if asked else {})}
    choice = (await verified_projects([message], db)).get(event.id)
    if (choice is None or choice.project not in business.BUSINESS_PROJECTS
            or await business.operations(db, [event.id]) or await _owner_in_thread(db, event)):
        return None
    message["staff"] = bool(await business.staff_messages(db, [message], {event.id: choice}))
    if row.get("operation") or message["staff"] and (
            business.for_owner(message) or await owner_evidence.shown(message)):
        return None
    return message, choice


async def staff_report(row: Row) -> tuple[bool, int | None]:
    """A message of the staff report chat, and its posting. Without a posting the model is not asked."""
    async with get_session() as db:
        found = await _read(db, row)
    if not found or not found[0]["staff"]:
        return False, None
    return True, await _posting(row, found[0])


def _settled(message: Row) -> Row:
    """Why nobody is asked: no operation, or the photo of a staff member is not read yet."""
    state = media_wait.state(message, utc_naive_now()) if message["staff"] else media_wait.READ
    return {"decision": NO_OPERATION if state == media_wait.READ else state, "reason": media_wait.REASONS.get(state, REASON)}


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
    if (closed and terminal_question(closed.body, row["event_id"]) == "resolved"
            and closed.body.get("closed_by") == NO_OPERATION and not without_financial_evidence(row)):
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
    # Re-read the scoped question under the Studio transaction: a closed question
    # cannot be reopened by the same unsuccessful clarification. Never infer
    # a financial operation or erase the previously received answer.
    question = await db.get(Doc, (QUESTION, str(row["event_id"])), with_for_update=True, populate_existing=True)
    terminal = terminal_question(question.body, row["event_id"]) if question else None
    if terminal == "resolved" and without_financial_evidence(row):
        return {"decision": NO_OPERATION, "reason": CLOSED_REASON, "unasked": reason, "waiting": False}
    if terminal == "answered":
        # The reply might confirm a real expense even without an extracted sum.
        # If this review could not decide, keep it unresolved instead of inventing
        # exclusion or repeatedly asking the same event's completed question.
        return {"decision": "clarify", "reason": reason, "waiting": False, "closed_question_reviewed": True}
    message = await dropped(db, row, policy)
    if message and message["staff"] and await _posting(row, message) is not None:
        message = None
    card = row.get("card")
    if message and not card and business.needs_work(message):
        card = await _card(message)
        if not card:
            message = None
    if message is None:
        return {"decision": "clarify", "reason": reason, "waiting": await ask(db, row, reason)}
    return {**_settled(message), "unasked": reason, "waiting": False,
            **({"card": card} if card else {})}


async def close_question(db: AsyncSession, row: Row, policy: Policy, question: Doc, review: Row) -> Row | None:
    """The same rule for a question asked before. A task or a problem keeps it open: old cards are not mass-made.

    Only a recent request of the staff report chat becomes a card here, and a known posting keeps the question.
    """
    message = await dropped(db, row, policy)
    if message is None or message["staff"] and await _posted(row, message):
        return None
    card = row.get("card")
    if business.needs_work(message) and not card:
        card = await _card(message) if message["staff"] else None
        if not card:
            return None
    question.body = {**question.body, "status": "resolved", "closed_by": NO_OPERATION}
    return {**review, **_settled(message), "unasked": review["reason"], "waiting": False,
            "at": utc_naive_now().isoformat(), **({"card": card} if card else {})}
