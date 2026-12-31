"""Fence a known unsent owner question before handing it to private coordinators."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import (
    FAST_OWNER_ROUTE,
    KIND,
    UNASKED,
    VERIFIED_OWNER_PROJECT,
    decision_context,
)
from vera_shared.inbox.read_policy import linked_history, work_source
from vera_shared.inbox.routing import JIRA_ONLY
from vera_shared.inbox.runtime_rapid import handover_card
from vera_shared.inbox.source_link import visible_source
from vera_shared.office.intake_common import office_room

PENDING_GRACE = timedelta(seconds=35)
KNOWN_UNSENT = ("pending", "rejected", "sending")


async def source_current(db: AsyncSession, event: EventRow, project: str | None, *, verified: bool) -> bool:
    if (not visible_source(event) or event.project in JIRA_ONLY
            or event.source not in {"telegram", "whatsapp", "zalo", "gmail"}):
        return False
    row = {"id": event.id, "source": event.source, "account": event.account, "meta": event.metadata_ or {},
           "project": event.project, "content": (event.content_text or "")[:4000]}
    if work_source(row, set()) or linked_history(row):
        return False
    choice = await policy.resolve_project(row, session=db)
    return (not choice.question and choice.project == project and choice.project not in JIRA_ONLY
            and (not verified or choice.reason == "verified"))


def _manual(question: Item, *, unasked: bool = False) -> None:
    kept = {key: value for key, value in question.body.items()
            if key not in {"retry_at", "repeat_at", UNASKED}}
    question.body = {**kept, "delivery": "manual", **({UNASKED: True} if unasked else {})}


async def hand_over(db: AsyncSession, question: Item) -> bool:
    """The caller holds the delivery row lock and has proof no message was sent on this attempt."""
    body = question.body
    if (body.get(FAST_OWNER_ROUTE) is not True or body.get("status") != "open"
            or body.get("owner_decision") is not True or body.get("room") != office_room()
            or body.get("grouped_with") or body.get("delivery") not in KNOWN_UNSENT):
        return False
    ident, prompt, project = body.get("event_id"), body.get("question"), body.get("project")
    if (type(ident) is not int or not 0 < ident < 2**63 or str(ident) != question.id
            or not isinstance(prompt, str) or not decision_context(body.get("owner_context"), prompt)
            or project in JIRA_ONLY):
        _manual(question)
        return True
    event = await db.get(EventRow, ident, with_for_update=True, populate_existing=True)
    if event is None or not await source_current(
        db, event, project, verified=body.get(VERIFIED_OWNER_PROJECT) is True,
    ):
        _manual(question)
        return True
    receipt = await db.get(Item, ("inbox_receipt", question.id), with_for_update=True)
    if receipt is not None and receipt.body.get("task_id"):
        _manual(question)
        return True
    result = {"question": prompt, "project": project, "matter": body.get("matter"),
              "importance": event.importance or 0, "_owner_question_unavailable": True}
    kind = handover_card.OWNER
    task = await handover_card.open_card(db, {"id": ident, "source": event.source}, result, kind)
    _manual(question, unasked=True)
    if receipt is not None:
        receipt.body = {**receipt.body, "decision": "action", "task_id": task, "review": False,
                        "reason": handover_card.reason(kind), **handover_card.marks(kind)}
    return True


async def recover_pending(now: datetime, *, limit: int = 20) -> None:
    """A stopped or unconfigured bot cannot leave a new direct question pending indefinitely."""
    body = Item.body
    async with get_session() as db:
        items = (await db.scalars(select(Item).where(
            Item.kind == KIND, body["room"].as_string() == office_room(),
            body[FAST_OWNER_ROUTE].as_boolean().is_(True),
            body["status"].as_string() == "open", body["delivery"].as_string() == "pending",
            body["at"].as_string() <= (now - PENDING_GRACE).isoformat(),
        ).order_by(body["at"].as_string()).limit(limit).with_for_update(skip_locked=True))).all()
        for item in items:
            await hand_over(db, item)
