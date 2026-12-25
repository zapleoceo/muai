"""Wake the dispatcher as soon as what an input waits for is ready."""
from __future__ import annotations

import logging

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

MEDIA = "media"
TRIAGE = "verify_after_triage"
# The last state of a job that used up its attempts. Only a new fact, an answer or a manual retry resumes it.
FAILED = "failed"
# What such a resumption starts from zero.
COUNTERS = frozenset(("rechecks", "retry_since", "failures", "error", "doubts", "triage_waits", "media_since", "manual_review",
                      "failed_at", "failed_why"))


async def wake(event_id: int, reaction: str) -> bool:
    """Make the job that waits for `reaction` due now. Any other, running or finished job stays as it is."""
    async with get_session() as db:
        job = await db.get(Item, ("inbox_job", str(event_id)), with_for_update=True)
        failed = job is not None and job.body.get("state") == FAILED
        if job is None or not failed and (
                job.body.get("state") not in ("specialist", "fallback") or job.body.get("fence")
                or not job.body.get("due")):
            return False
        receipt = await db.get(Item, ("inbox_receipt", str(event_id)))
        if receipt is None or receipt.body.get("decision") != "pending" or receipt.body.get("reaction") != reaction:
            return False
        if failed:
            job.body = {**{k: v for k, v in job.body.items() if k not in COUNTERS}, "state": "fallback", "rechecks": 1}
        job.body = {**job.body, "due": utc_naive_now().isoformat(timespec="microseconds")}
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
        return True


async def try_wake(event_id: int, reaction: str) -> None:
    """A failed wake-up must not harm the caller's result: the job keeps its own check time."""
    try:
        await wake(event_id, reaction)
    except Exception as e:
        log.warning("event %s: inbox wake-up failed: %s", event_id, type(e).__name__)
