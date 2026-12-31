"""Deliver a confirmed owner choice through the existing inbox question queue."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.inbox.clarification import (
    decision_context,
    request_clarification,
    telegram_allowed,
)
from vera_shared.inbox.policy import confidence_threshold
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.runtime_rapid import handover_repeat, owner_reply
from vera_shared.ingest.envelope import parse_content
from vera_shared.office import decision_kind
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
    if reply := await owner_reply.find(db, row):
        result["_owner_reply_event"] = reply
        return False
    if await handover_repeat.open_repeat(db, row):
        result["_open_case"] = True
        return False  # An agent already works on this case and decides whether a new blocker needs the owner.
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
        fast_owner_route=True,
        verified_owner_project=row["_project_choice"].reason == "verified",
        matter=result.get("matter"),
        **delivery,
    )
    if queued:
        result["_owner_question_queued"] = True
    return queued
