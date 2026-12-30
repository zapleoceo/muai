"""Where inputs lose time and which ones are stuck. Counts, clocks and event numbers only, never the content."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import stuck
from dashboard.console.inbox.marks import decision_samples
from dashboard.console.sla import percentile

OK_OUTCOMES = ("ok", "success")
STUCK_SCAN = timedelta(days=7)
STUCK_PAGE = 200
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


# A video or a link has a media kind too, but nobody recognizes it, so it never waits for a text.
_RECOGNIZED = Event.metadata_["media_recognition"].as_string().is_not(None) | (Event.triage_status == "media_pending")


async def _model_failed(s: AsyncSession, ids: list[int]) -> dict[int, bool]:
    """True for an input with a pass that got no answer. A step that the next model covered is not a failure."""
    passes: dict[int, dict[datetime, bool]] = {}
    for ident, at, outcome in await s.execute(
            select(Attempt.item_id, Attempt.at, Attempt.outcome).where(Attempt.item_id.in_(ids))):
        # The attempts of one pass are stored together and share their time.
        found = passes.setdefault(ident, {})
        found[at] = found.get(at, False) or outcome in OK_OUTCOMES
    return {ident: not all(found.values()) for ident, found in passes.items()}


async def _media_refs(s: AsyncSession, refs: set[str]) -> set[str]:
    # Only canonical bigint strings matched the old join. Keep the indexed events.id numeric.
    ids = []
    for ref in refs:
        if not ref or len(ref) > 20 or not ref.removeprefix("-").isdecimal():
            continue
        ident = int(ref)
        if str(ident) == ref and -(2**63) <= ident < 2**63:
            ids.append(ident)
    if not ids:
        return set()
    recognized = await s.scalars(select(Event.id).where(Event.id.in_(ids), _RECOGNIZED))
    return {str(ident) for ident in recognized}


async def _facts(s: AsyncSession, samples: list[tuple[int, int | None, bool]]) -> list[Row]:
    result: list[Row] = []
    for start in range(0, len(samples), _CHUNK):
        part = {ident: (ms, ok) for ident, ms, ok in samples[start:start + _CHUNK]}
        asked = await _model_failed(s, list(part))
        rows = (await s.execute(
            select(Item.id, Item.source, Item.received_at, Item.kv_receipt, Item.kv_job,
                   Item.source_kind, Item.source_ref)
            .where(Item.id.in_(part)))).all()
        media = await _media_refs(s, {r.source_ref for r in rows if r.source_kind == "event"})
        for ident, source, received, receipt, job, kind, ref in rows:
            ms, ok = part[ident]
            result.append({"source": source or "unknown", "received_at": received, "receipt": receipt, "job": job,
                           "media": kind == "event" and ref in media, "ms": ms, "ok": ok,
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


def _stuck_page(found: list[Row], after: int) -> Row:
    """The totals cover every stuck input. The numbers come in pages by event number, so a page never shifts."""
    left = sorted((item for item in found if item["id"] > after), key=lambda item: item["id"])
    page = left[:STUCK_PAGE]
    return {"count": len(found), "stages": dict(Counter(item["stage"] for item in found)), "items": page,
            "next_after": page[-1]["id"] if len(left) > STUCK_PAGE else None}


async def flow_report(hours: Annotated[int, Query(ge=1, le=168)] = 24,
                      stuck_after: Annotated[int, Query(ge=0)] = 0) -> Row:
    now = utc_naive_now()
    async with get_session() as s:
        rows = await _facts(s, await decision_samples(s, now - timedelta(hours=hours), now))
    sources: dict[str, list[Row]] = {}
    for row in rows:
        sources.setdefault(row["source"], []).append(row)
    found = await stuck.find_stuck(STUCK_SCAN)
    return {"generated_at": now.isoformat(), "window_h": hours, "target_s": DECISION_SLA_MS // 1000,
            **_group(rows), "sources": {name: _group(part) for name, part in sorted(sources.items())},
            "stuck": _stuck_page(found, stuck_after)}
