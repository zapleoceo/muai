"""Read-only SLA breakdown. No event text, addresses or task IDs leave this module."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from math import ceil
from statistics import median

from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.read_policy import Row, visible, work
from vera_shared.inbox.runtime_rapid import ci, payments
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state as st


def _utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def _reason(row: Row, since: datetime | None, now: datetime) -> str:
    if since and row["received_at"] < since:
        return "before_unified"
    if ci.ci_notice(row):
        return "ci_check"
    if payments.payment_notice(row):
        return "payment_check"
    if row["source"] == "voice_command":
        return "voice_check"
    if jobs.elapsed(row["received_at"], now) <= DECISION_SLA_MS:
        return "in_budget"
    if row["status"] != "done":
        return "triage_incomplete"
    return "missing"


async def report() -> Row:
    """Group the last 24 h by source, with the same visibility checks as the inbox."""
    now = utc_naive_now()
    cfg = await st.find("inbox", "config") or {}
    since = _utc(cfg["unified_since"]) if cfg.get("unified_since") else None
    chats = await repo.work_chats()
    counts: dict[str, Counter] = {}
    samples: dict[str, list[int]] = {}
    cursor = None
    while True:
        rows = await repo.events(since=now - timedelta(days=7), before=cursor, limit=500)
        for row in rows:
            start = row["received_at"]
            if not now - timedelta(days=1) <= start <= now or not visible(row) or work(row, chats):
                continue
            src = row["source"]
            group = counts.setdefault(src, Counter())
            group["visible"] += 1
            receipt = row["receipt"] or {}
            if not receipt.get("at"):
                group[_reason(row, since, now)] += 1
                continue
            try:
                delay = jobs.elapsed(start, _utc(receipt["at"]))
            except (ValueError, TypeError):
                group["invalid_clock"] += 1
                continue
            group["decided"] += 1
            group["in_time" if delay <= DECISION_SLA_MS else "late"] += 1
            samples.setdefault(src, []).append(delay)
        if len(rows) < 500:
            break
        cursor = rows[-1]["at"], rows[-1]["id"]
    data = {k: dict(v) for k, v in counts.items()}
    for src, values in samples.items():
        data[src].update(
            median_ms=median(values), p95_ms=sorted(values)[ceil(0.95 * len(values)) - 1]
        )
    return data
