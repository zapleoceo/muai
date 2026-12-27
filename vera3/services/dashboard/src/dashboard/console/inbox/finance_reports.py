"""Close the Financier's open questions about a business project that need no answer of the owner."""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import business, jobs
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.policy import load_policy
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.financier import event_outcome, event_queue
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
PAGE = 16


async def _close(key: str) -> bool:
    async with st.atomic(), st._use() as db:
        # Same lock order as the answer writer: job, event, question, receipt.
        job = await st.find(jobs.INPUT, key) or {}
        if any(job.get(name) for name in ("due", "fence", "revisit")):
            return False
        ident = int(key)
        project = (await event_queue.reports(db, ids=[ident], lock=True)).get(ident)
        question = await db.get(Item, (KIND, key), with_for_update=True, populate_existing=True)
        asked = await st.find(event_queue.KIND, key) or {}
        receipt = await st.find(repo.RECEIPT, key) or {}
        # Another question about the same event is not this case and keeps waiting for the owner.
        if (not question or question.body.get("status") != "open"
                or question.body.get("question") != redact_view(str(asked.get("reason") or "").strip())
                or any(receipt.get(name) for name in ("task_id", "tx_id", "owner_action_id"))):
            return False
        # No answer is written: the owner did not say anything.
        if not project:
            rows = await event_queue.handoffs(db, ids=[ident], lock=True)
            if not rows or asked.get("revision") != rows[0]["revision"]:
                return False
            policy = await load_policy(rows[0]["project"], "finance", db)
            review = await event_outcome.close_question(db, rows[0], policy, question, asked)
            if review:
                # The receipt stays with the Financier, so a posting linked later is reviewed again.
                await st.put(event_queue.KIND, key, review)
            return bool(review)
        question.body = {**question.body, "status": "resolved", "closed_by": business.RULE}
        if receipt:
            clean = {k: v for k, v in receipt.items() if k != "question"}
            await st.put(repo.RECEIPT, key, {
                **clean, "decision": "memory", "reason": business.REASON, "summary": business.REASON,
                "review": False, "clarification": False, "reaction": "memory", "dispatcher_reaction": "no_action",
                "project": project, "project_rule": business.RULE})
        return True


async def close_reports(after: str = "") -> str:
    """One page of open questions raised by the Financier. Returns the cursor, empty after the last page."""
    question, asked = aliased(Item), aliased(Item)
    async with get_session() as db:
        keys = list(await db.scalars(
            select(question.id).join(asked, (asked.kind == event_queue.KIND) & (asked.id == question.id))
            .where(question.kind == KIND, question.id > after,
                   question.body["room"].as_string() == office_room(),
                   question.body["status"].as_string() == "open",
                   asked.body["decision"].as_string() == "clarify")
            .order_by(question.id).limit(PAGE)))
    count = 0
    for key in keys:
        try:
            count += key.isdecimal() and await _close(key)
        except Exception as exc:
            log.warning("project report left open: %s", type(exc).__name__)
    if count:
        log.info("Closed finance questions of business projects: %d", count)
    return keys[-1] if len(keys) == PAGE else ""
