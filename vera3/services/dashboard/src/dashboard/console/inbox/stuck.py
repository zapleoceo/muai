"""Which inputs stopped moving and at which stage. Event numbers only, never the content."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.read_policy import Row, linked_history, visible, work
from vera_shared.inbox.wake import FAILED
from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state as st

PAGE = 500
# The catch-up pass runs every 17 s, so a missing job after a minute is a loss, not a delay.
NO_JOB_AFTER = timedelta(seconds=60)
# Leases last 12 s, so an attempt that is five minutes overdue will not start by itself.
ATTEMPT_LATE = timedelta(minutes=5)
# The media worker retries after 2 and 15 min. An hour without text means recognition stalled.
MEDIA_AFTER = timedelta(hours=1)
CLOSED_JOBS = frozenset({"excluded", "manual", "existing", "decided"})


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def stuck_stage(row: Row, job: Row | None, now: datetime) -> str | None:
    """The stage where the input stopped, or None while it moves or is already decided."""
    receipt, job = row.get("receipt") or {}, job or {}
    age, due = now - row["received_at"], _utc(job.get("due"))
    if receipt.get("answer_unresolved"):
        return "answer_unresolved"
    if receipt and receipt.get("decision") != "pending" or not receipt and job.get("state") in CLOSED_JOBS:
        return None
    if not receipt and not job:
        return "no_job" if age > NO_JOB_AFTER else None
    if job.get("state") == FAILED:
        return FAILED
    if row.get("status") == "media_pending":
        return "media_stalled" if age > MEDIA_AFTER else None
    if age <= ATTEMPT_LATE or due and due >= now - ATTEMPT_LATE:
        return None
    return "no_attempt"


async def _jobs(ids: list[int]) -> dict[int, Row]:
    async with get_session() as db:
        rows = await db.execute(select(Item.id, Item.body).where(
            Item.kind == jobs.INPUT, Item.id.in_([str(i) for i in ids])))
        return {int(key): body or {} for key, body in rows}


async def find_stuck(scan: timedelta) -> list[Row]:
    """The oldest first. The selection is the one of the inbox: visible private inputs of the single triage."""
    now = utc_naive_now()
    cfg = await st.find("inbox", "config") or {}
    since = max(filter(None, (_utc(cfg.get("unified_since") or cfg.get("since")), now - scan)))
    chats = await repo.work_chats()
    found: list[Row] = []
    cursor = None
    while True:
        rows = await repo.events(since=since, before=cursor, limit=PAGE, stuck_closed_states=CLOSED_JOBS)
        keep = [r for r in rows if since <= r["received_at"] <= now
                and visible(r) and not linked_history(r) and not work(r, chats)]
        # Voice and mail cards own their inputs without a receipt here.
        linked = await repo.existing([r["id"] for r in keep if not r.get("receipt")])
        tickets = await _jobs([r["id"] for r in keep]) if keep else {}
        for row in keep:
            stage = None if row["id"] in linked else stuck_stage(row, tickets.get(row["id"]), now)
            if stage:
                found.append({"id": row["id"], "stage": stage, "source": row["source"],
                              "age_s": int((now - row["received_at"]).total_seconds())})
        if len(rows) < PAGE:
            return sorted(found, key=lambda item: -item["age_s"])
        cursor = rows[-1]["at"], rows[-1]["id"]
