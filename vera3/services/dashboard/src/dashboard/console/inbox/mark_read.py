"""After a saved decision ask the Gmail ingestor to mark one new letter as read."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta

import httpx
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import repo
from dashboard.console.inbox.mark_read_gate import may_mark_read
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
NEW = timedelta(hours=1)
# History, retries by hand and answered questions are never marked.
_NOT_NEW = ("tail", "manual_retry", "clarification", "revisit")
# The decision is usually saved before triage ends; the letter is looked at again after these pauses.
TRIAGE_WAITS = (0, 20, 60, 180, 600)
_WAITING = ("pending", "processing", "media_pending")
_running: set[asyncio.Task] = set()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, trust_env=False)


async def _triaged(ident: int) -> Row | None:
    for pause in TRIAGE_WAITS:
        await asyncio.sleep(pause)
        rows = await repo.events(ident=ident, detail=True)
        if not rows or rows[0]["status"] not in _WAITING:
            return rows[0] if rows else None
    return None


async def _mark(ident: int) -> None:
    try:
        row = await _triaged(ident)
        if not row or not may_mark_read(row, await st.find(repo.RECEIPT, str(ident))):
            return
        account = row["account"] or ""
        letter = message_id(account, row["source_event_id"] or "")
        if not account or not letter:
            return
        async with _client() as client:
            response = await client.post(
                gmail_mark_read.INGESTOR_URL + gmail_mark_read.PATH,
                json={"message_id": letter, "account": account},
                headers={"X-Internal-Secret": os.environ.get("INTERNAL_SECRET", "")})
        if response.status_code != 200:
            log.warning("gmail mark_read refused: event %s, HTTP %s", ident, response.status_code)
    except Exception as exc:  # the decision is already saved and stays as it is
        log.warning("gmail mark_read failed: event %s, %s", ident, type(exc).__name__)


def after_decision(ticket: Row, row: Row) -> asyncio.Task | None:
    """Runs in the background so the decision budget is not spent on Gmail. Off means no call."""
    if (gmail_mark_read.mode() == "off" or row.get("source") != "gmail"
            or any(ticket.get(key) for key in _NOT_NEW)
            or min(row["at"], row["received_at"]) < utc_naive_now() - NEW):
        return None
    task = asyncio.create_task(_mark(row["id"]))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task
