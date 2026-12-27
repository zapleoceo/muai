"""Server side of the permission to mark a letter read: everything is read again from the database."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from vera_shared.auth import internal_secret_ok
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import marks, repo
from dashboard.console.inbox.mark_read_ci import admitted
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

NEW = timedelta(hours=1)
# The decision is usually saved before triage ends; the letter is looked at again after these pauses.
TRIAGE_WAITS = (0, 20, 60, 180, 600)
# A failed run waits for somebody to take or close its card, which often takes hours.
WINDOW = timedelta(hours=24)
# Reactions of an inbox_items row that leave the letter nobody's business.
_QUIET = (None, "no_action", "spam")
router = APIRouter()


def stamp(receipt: Row) -> str:
    """Version of the whole saved decision: any later change gives another one."""
    text = json.dumps(receipt, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def fresh(row: Row, window: timedelta = NEW) -> bool:
    """History is never marked: both the letter and its arrival are recent."""
    since = utc_naive_now() - window
    return all(row.get(key) is not None and row[key] >= since for key in ("at", "received_at"))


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
    return None if await admitted(row, receipt, exact=asked.exact) else gmail_mark_read.NOT_ADMITTED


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
