"""Where every input of the window is now and which ones stopped moving. Event numbers only, never content."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from math import ceil
from statistics import median

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, media_wait, repo
from dashboard.console.inbox.policy import Row, linked_history, visible, work
from dashboard.console.studio_team import state as st

PAGE = 500
WINDOW = timedelta(days=1)
SCAN = timedelta(days=7)
# The catch-up pass runs every 17 s, so a missing job after a minute is a loss, not a delay.
NO_JOB_AFTER = timedelta(seconds=60)
# Leases last 12 s and the slowest automatic recheck is due within 5 min of the previous one.
ATTEMPT_LATE = timedelta(minutes=5)
# The media worker retries after 2 and 15 min. An hour without text means recognition stalled.
MEDIA_AFTER = timedelta(hours=1)
STUCK_LIMIT = 200
CLOSED_JOBS = frozenset({"excluded", "manual", "existing", "decided"})


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def stage(row: Row, job: Row | None, now: datetime) -> tuple[str, str | None]:
    """(current stage, reason it is stuck or None)."""
    receipt, job = row.get("receipt") or {}, job or {}
    age = now - row["received_at"]
    due = _utc(job.get("due"))
    if not receipt:
        if job.get("state") in CLOSED_JOBS:
            return job["state"], None
        if not job:
            return "no_job", "no_job" if age > NO_JOB_AFTER else None
        return "queued", "undecided" if age > ATTEMPT_LATE else None
    if receipt.get("decision") != "pending":
        return "decided", None
    if row.get("status") == media_wait.RECOGNIZING and receipt.get("reaction") == media_wait.REACTION:
        return "media", "media_stalled" if age > MEDIA_AFTER else None
    if job.get("manual_review"):
        return "slow_lane", "slow_lane"
    if job.get("fence") or (due and due >= now - ATTEMPT_LATE):
        return "rechecking", None
    return "rechecking", "no_attempt" if age > ATTEMPT_LATE else None


def _first_ms(receipt: Row) -> int | None:
    value = receipt.get("first_ms", receipt.get("decision_ms"))
    return value if type(value) is int else None


async def _jobs(ids: list[int]) -> dict[int, Row]:
    if not ids:
        return {}
    async with get_session() as db:
        rows = await db.execute(select(Item.id, Item.body).where(
            Item.kind == jobs.INPUT, Item.id.in_([str(i) for i in ids])))
        return {int(key): body or {} for key, body in rows}


async def _page(rows: list[Row], since: datetime | None, chats: set[str], now: datetime) -> list[Row]:
    keep = [r for r in rows if r["received_at"] <= now and not (since and r["received_at"] < since)
            and visible(r) and not linked_history(r) and not work(r, chats)]
    # Voice and mail cards own their inputs without a receipt here.
    linked = await repo.existing([r["id"] for r in keep if not r.get("receipt")])
    return [r for r in keep if r["id"] not in linked]


async def report(*, window: timedelta = WINDOW, scan: timedelta = SCAN) -> Row:
    """Stages and first-reaction SLA of the window; stuck numbers from the whole scan."""
    now = utc_naive_now()
    cfg = await st.find("inbox", "config") or {}
    since = _utc(cfg.get("unified_since") or cfg.get("since"))
    chats = await repo.work_chats()
    stages, reasons = Counter(), Counter()
    first: list[int] = []
    final: list[int] = []
    late_open = 0
    stuck: list[Row] = []
    cursor = None
    while True:
        rows = await repo.events(since=now - max(scan, window), before=cursor, limit=PAGE)
        keep = await _page(rows, since, chats, now)
        tickets = await _jobs([r["id"] for r in keep])
        for row in keep:
            name, why = stage(row, tickets.get(row["id"]), now)
            receipt = row.get("receipt") or {}
            if row["received_at"] >= now - window:
                stages[name] += 1
                if (ms := _first_ms(receipt)) is not None:
                    first.append(ms)
                elif not receipt and now - row["received_at"] > timedelta(milliseconds=DECISION_SLA_MS):
                    late_open += 1
                if name == "decided" and type(receipt.get("decision_ms")) is int:
                    final.append(receipt["decision_ms"])
            if why:
                reasons[why] += 1
                stuck.append({"id": row["id"], "stage": why, "reaction": receipt.get("reaction"),
                              "age_s": int((now - row["received_at"]).total_seconds())})
        if len(rows) < PAGE:
            break
        cursor = rows[-1]["at"], rows[-1]["id"]
    on_time = sum(ms <= DECISION_SLA_MS for ms in first)
    measured = len(first) + late_open
    ordered = sorted(first)
    stuck.sort(key=lambda item: -item["age_s"])
    return {
        "at": jobs.stamp(now), "window_h": window.total_seconds() / 3600,
        "stages": dict(stages),
        "sla": {"target_ms": DECISION_SLA_MS, "measured": measured, "on_time": on_time,
                "late": measured - on_time, "share": round(on_time / measured, 4) if measured else None,
                "median_ms": median(ordered) if ordered else None,
                "p95_ms": ordered[ceil(0.95 * len(ordered)) - 1] if ordered else None},
        "final_median_ms": median(final) if final else None,
        "stuck": {"count": len(stuck), "reasons": dict(reasons), "items": stuck[:STUCK_LIMIT]},
    }
