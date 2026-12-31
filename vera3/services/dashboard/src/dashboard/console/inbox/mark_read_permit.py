"""Server side of the permission to mark a letter read: everything is read again from the database."""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from vera_shared.auth import internal_secret_ok
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
from vera_shared.inbox.runtime_rapid.mark_read_timing import WINDOW, fresh, stamp
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.office.areas import load_rules

from dashboard.console.inbox import marks
from dashboard.console.studio_team import state as st

# Reactions of an inbox_items row that leave the letter nobody's business.
_QUIET = (None, "no_action", "spam")
router = APIRouter()


async def refusal(asked: gmail_mark_read.MarkRead) -> str | None:
    """A reason code, or None when this very letter may be marked now."""
    if gmail_mark_read.mode() == "off":
        return "mark_read_off"
    if not gmail_mark_read.scoped(asked, gmail_mark_read.exact_scope()):
        return "outside_exact_scope"
    rows = await repo.events(ident=asked.event_id, detail=True)
    if not rows:
        return "event_not_found"
    row = rows[0]
    account = row["account"] or ""
    if (row["source"] != "gmail" or account.casefold() != asked.account.casefold()
            or message_id(account, row["source_event_id"] or "") != asked.message_id):
        return "event_mismatch"
    if not fresh(row, WINDOW):
        return "event_not_fresh"
    receipt = await st.find(repo.RECEIPT, str(asked.event_id))
    if not receipt:
        return "decision_missing"
    mark = (await marks.marks([asked.event_id])).get(asked.event_id) or {}
    # A checked CI failure is assigned to a developer's card, not to the owner.
    quiet = (*_QUIET, "assign") if receipt.get("ci_key") else _QUIET
    if (stamp(receipt) != asked.decision or mark.get("reaction") not in quiet
            or mark.get("expected") or mark.get("tx_id")):
        return "decision_changed"
    if not await admitted(row, receipt, exact=asked.exact):
        return gmail_mark_read.NOT_ADMITTED
    # Triage can commit "done" before the separate project override. Use its account
    # matcher directly so a work mailbox never depends on the event's stale project.
    rules = load_rules()
    membership = ProjectMembershipRow
    async with get_session() as db:
        projects = await db.scalars(select(membership.project).join(
            EventRow, EventRow.account.ilike(membership.key)).where(
            EventRow.id == asked.event_id, membership.kind == "account"))
        if any(project == "itstep" or rules.is_work_project(project) for project in projects):
            return "work_account"
    return None


@router.post(gmail_mark_read.PERMIT_PATH, include_in_schema=False)
async def permit(request: Request, asked: gmail_mark_read.MarkRead) -> dict[str, str | None]:
    if not internal_secret_ok(request.headers.get("x-internal-secret"),
                              os.environ.get("INTERNAL_SECRET")):
        raise HTTPException(401, "invalid_grant")
    # A pre-pilot dashboard must not accidentally grant the stricter mode to a newer ingestor.
    result = {"refused": await refusal(asked)}
    if asked.exact:
        result["scope"] = "exact"
    return result
