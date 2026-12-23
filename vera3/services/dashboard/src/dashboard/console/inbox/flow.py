"""Where inputs lose time and which ones are stuck. Counts, clocks and event numbers only, never the content."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Query
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import recovery
from dashboard.console.inbox.marks import decision_samples
from dashboard.console.inbox.policy import Row
from dashboard.console.sla import percentile

OK_OUTCOMES = ("ok", "success")
STUCK_PAGES = 10
_CHUNK = 500


def late_cause(facts: Row) -> str:
    """The first stage that explains the delay, from the most specific one to the model itself."""
    receipt, job = facts["receipt"] or {}, facts["job"] or {}
    checks = (
        ("undecided", facts["ms"] is None),
        ("second_pass", job.get("second_pass")),
        ("owner_answer", job.get("clarification") or receipt.get("clarification")),
        ("ci_check", receipt.get("reaction") == "ci" or receipt.get("ci_key")),
        ("media", facts["media"]),
        ("model_error", facts["failed"]),
        ("recheck", job.get("rechecks")),
        ("model_slow", facts["asked"]),
    )
    return next((name for name, hit in checks if hit), "other")


async def _facts(s: AsyncSession, samples: list[tuple[int, int | None, bool]]) -> list[Row]:
    result: list[Row] = []
    for start in range(0, len(samples), _CHUNK):
        part = {ident: (ms, ok) for ident, ms, ok in samples[start:start + _CHUNK]}
        asked: dict[int, bool] = {}
        for ident, outcome in await s.execute(
                select(Attempt.item_id, Attempt.outcome).where(Attempt.item_id.in_(part))):
            asked[ident] = asked.get(ident, False) or outcome not in OK_OUTCOMES
        rows = await s.execute(
            select(Item.id, Item.source, Item.received_at, Item.kv_receipt, Item.kv_job,
                   Event.metadata_["media_kind"].as_string())
            .outerjoin(Event, (Item.source_kind == "event") & (cast(Event.id, String) == Item.source_ref))
            .where(Item.id.in_(part)))
        for ident, source, received, receipt, job, media in rows:
            ms, ok = part[ident]
            result.append({"source": source or "unknown", "received_at": received, "receipt": receipt, "job": job,
                           "media": bool(media), "ms": ms, "ok": ok,
                           "asked": ident in asked, "failed": asked.get(ident, False)})
    return result


def _group(rows: list[Row]) -> Row:
    times = sorted(row["ms"] / 1000 for row in rows if row["ms"] is not None)
    within = sum(row["ok"] for row in rows)
    received = [row["received_at"] for row in rows if row["received_at"]]
    return {"total": len(rows), "within": within, "share_pct": round(100 * within / len(rows), 1) if rows else None,
            "undecided_late": len(rows) - len(times), "p50_s": percentile(times, 50), "p95_s": percentile(times, 95),
            "last_received_at": max(received).isoformat() if received else None,
            "late": dict(Counter(late_cause(row) for row in rows if not row["ok"]).most_common())}


async def _stuck(now: datetime) -> tuple[list[Row], bool]:
    """A page can be empty after the filters while older ones are not, so the cursor decides when to stop."""
    items: list[Row] = []
    before = 0
    for _ in range(STUCK_PAGES):
        page = await recovery.backlog(before)
        items += [{"event_id": item["event_id"], "reason": item["reason"],
                   "age_s": int((now - datetime.fromisoformat(item["received_at"])).total_seconds())}
                  for item in page["items"]]
        if not page["more"]:
            return items, False
        before = page["next"]
    return items, True


async def flow_report(hours: Annotated[int, Query(ge=1, le=168)] = 24) -> Row:
    now = utc_naive_now()
    async with get_session() as s:
        rows = await _facts(s, await decision_samples(s, now - timedelta(hours=hours), now))
    sources: dict[str, list[Row]] = {}
    for row in rows:
        sources.setdefault(row["source"], []).append(row)
    stuck, more = await _stuck(now)
    return {"generated_at": now.isoformat(), "window_h": hours, "target_s": DECISION_SLA_MS // 1000,
            **_group(rows), "sources": {name: _group(part) for name, part in sorted(sources.items())},
            "stuck": stuck, "stuck_more": more}
