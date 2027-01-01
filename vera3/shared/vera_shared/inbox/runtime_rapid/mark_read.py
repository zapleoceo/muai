"""After a saved decision ask the Gmail ingestor to mark one new letter as read."""
from __future__ import annotations

import asyncio
import logging
import os

import httpx

from vera_shared.db import studio_state as st
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.runtime_rapid.ci import ci_notice
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
from vera_shared.inbox.runtime_rapid.mark_read_timing import (
    NEW,
    ORDINARY_TRIAGE_WAITS,
    TRIAGE_WAITS,
    WINDOW,
    fresh,
    stamp,
)
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.office.mail_intake import ci_service

log = logging.getLogger(__name__)
# History and retries by hand are never marked.
_NOT_NEW = ("tail", "manual_retry", "revisit")
_WAITING = ("pending", "processing", "media_pending")
_running: set[asyncio.Task] = set()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, trust_env=False)


async def _ordinary_triage(ident: int) -> Row | None:
    for pause in ORDINARY_TRIAGE_WAITS:
        await asyncio.sleep(pause)
        status = await repo.triage_status(ident)
        if status == "done":
            rows = await repo.events(ident=ident, detail=True)
            row = rows[0] if rows else None
            if row and row["status"] == "done":
                return row
            status = row["status"] if row else None
        if status not in _WAITING:
            return None
    return None


async def _triaged(ident: int) -> Row | None:
    for pause in TRIAGE_WAITS:
        await asyncio.sleep(pause)
        rows = await repo.events(ident=ident, detail=True)
        if not rows or rows[0]["status"] not in _WAITING:
            return rows[0] if rows else None
        if not ci_notice(rows[0]):
            return await _ordinary_triage(ident)
    return None


async def _mark(ident: int) -> None:
    try:
        row = await _triaged(ident)
        receipt = await st.find(repo.RECEIPT, str(ident))
        if not row or not receipt or not fresh(row, WINDOW):
            return
        account = row["account"] or ""
        letter = message_id(account, row["source_event_id"] or "")
        if not account or not letter:
            return
        scope = gmail_mark_read.exact_scope()
        asked = gmail_mark_read.MarkRead(event_id=ident, message_id=letter, account=account,
                                         decision=stamp(receipt), exact=scope is not None)
        if not gmail_mark_read.scoped(asked, scope) or not await admitted(row, receipt, exact=asked.exact):
            return
        async with _client() as client:
            response = await client.post(
                gmail_mark_read.INGESTOR_URL + gmail_mark_read.PATH,
                json=asked.model_dump(),
                headers={"X-Internal-Secret": os.environ.get("INTERNAL_SECRET", "")})
        if response.status_code != 200:
            log.warning("gmail mark_read refused: event %s, HTTP %s %s", ident,
                        response.status_code, response.json().get("detail"))
    except Exception as exc:  # the decision is already saved and stays as it is
        log.warning("gmail mark_read failed: event %s, %s", ident, type(exc).__name__)


def enabled() -> bool:
    return gmail_mark_read.mode() != "off"


def _start(ident: int) -> asyncio.Task:
    existing = next((task for task in _running if task.get_name() == str(ident)), None)
    if existing is not None:
        return existing
    task = asyncio.create_task(_mark(ident), name=str(ident))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


def after_decision(ticket: Row, row: Row) -> asyncio.Task | None:
    """Runs in the background so the decision budget is not spent on Gmail. Off means no call."""
    answered = ticket.get("clarification") and row.get("owner_answer")
    if (not enabled() or row.get("source") != "gmail"
            or any(ticket.get(key) for key in _NOT_NEW)
            or ticket.get("clarification") and not answered
            or not fresh(row, WINDOW if answered else NEW)
            # With the Office mail intake on a CI letter is only pending here, see after_ci.
            or ci_notice(row) and ci_service.mode() == "on"):
        return None
    return _start(row["id"])


def after_ci(ident: int) -> asyncio.Task | None:
    """The mail intake has saved the checked attempt of a CI letter: this is its final decision."""
    return _start(ident) if enabled() else None


def in_flight() -> set[int]:
    return {int(task.get_name()) for task in _running}


def ask_again(idents: list[int]) -> None:
    for ident in idents:
        _start(ident)
