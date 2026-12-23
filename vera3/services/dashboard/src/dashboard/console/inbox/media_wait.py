"""Photos and voice are decided on their recognised text, never on the [photo] placeholder."""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from sqlalchemy import String, cast, or_, select, text
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.text_quality import split_header_body
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, repo
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
RECOGNIZING = "media_pending"
REACTION = "media"
WAITING = ("specialist", "fallback")
PAGE = 16
WINDOW = timedelta(days=7)
# "[photo]", "[voice: 12s]", "[sticker: 👍]" as written by ingestor_telegram.userbot.
_PLACEHOLDER = re.compile(r"\[[a-z_]{2,20}(?::[^\]\n]{0,40})?\]")


def awaiting(row: Row) -> bool:
    """The ingestor always writes a placeholder, so a non-empty text proves nothing yet.

    A caption is the sender's own words and is decided at once."""
    if row.get("status") != RECOGNIZING:
        return False
    content = row.get("content") or ""
    parts = split_header_body(content)
    return not _PLACEHOLDER.sub("", parts[1] if parts else content).strip()


def wait() -> Row:
    return {"route": "specialist", "reaction": REACTION}


async def _wake(ident: int) -> bool:
    key = str(ident)
    async with st.atomic(), st._use() as db:
        # Same lock order as the answer writer: job, event, receipt.
        job = await st.find(jobs.INPUT, key) or {}
        if job.get("fence") or job.get("state") not in WAITING:
            return False
        event = await db.get(Event, ident, with_for_update=True)
        receipt = await st.find(repo.RECEIPT, key) or {}
        if (not event or event.triage_status in (RECOGNIZING, "hidden")
                or receipt.get("decision") != "pending" or receipt.get("reaction") != REACTION
                or receipt.get("task_id")):
            return False
        await st.put(jobs.INPUT, key, {**job, "due": jobs.stamp(utc_naive_now())})
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
        return True


async def wake_recognized() -> int:
    """A recognised input goes back to the dispatcher now, not at its next scheduled recheck."""
    now = utc_naive_now()
    job, receipt = aliased(Item), aliased(Item)
    key = cast(Event.id, String)
    async with get_session() as db:
        ids = list(await db.scalars(
            select(Event.id).join(receipt, (receipt.kind == repo.RECEIPT) & (receipt.id == key))
            .join(job, (job.kind == jobs.INPUT) & (job.id == key))
            .where(Event.received_at >= now - WINDOW,
                   Event.triage_status.not_in((RECOGNIZING, "hidden")),
                   receipt.body["decision"].as_string() == "pending",
                   receipt.body["reaction"].as_string() == REACTION,
                   receipt.body["task_id"].as_string().is_(None),
                   job.body["state"].as_string().in_(WAITING),
                   job.body["fence"].as_string().is_(None),
                   or_(job.body["due"].as_string().is_(None), job.body["due"].as_string() > jobs.stamp(now)))
            .order_by(Event.id.desc()).limit(PAGE)))
    woken = 0
    for ident in ids:
        try:
            woken += await _wake(ident)
        except Exception as exc:
            log.warning("Recognised input left for its recheck: %s", type(exc).__name__)
    if woken:
        log.info("inbox recognised media woken: %d", woken)
    return woken
