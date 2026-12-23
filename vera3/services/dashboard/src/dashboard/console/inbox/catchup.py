"""Repair missing 087 inserts through the same durable queue as live traffic."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import (
    answered,
    continuity,
    delivery_recovery,
    finance_reports,
    jobs,
    media_wait,
    recovery,
    repo,
    second_pass,
    stuck_signal,
)
from dashboard.console.inbox.policy import Row, linked_history, visible, work
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
PAGE = 256
# Avoid polling in lockstep with the 30 s legacy reservation.
INTERVAL = 17

# Match migration 087, including the source fingerprint. Let 091 mirror the insert.
# A closed or ambiguous Room reference must not turn into a new assignment either.
_ENQUEUE = text("""
    INSERT INTO console_studio_items(kind, id, body)
    SELECT 'inbox_job', e.id::text, jsonb_build_object(
        'id', e.id::text, 'state', 'queued', 'due', CAST(:stamp AS text),
        'at', CAST(:stamp AS text), 'key', encode(sha256(convert_to(
            jsonb_build_array(e.source, e.account, e.source_event_id)::text, 'UTF8')), 'hex'))
    FROM events e
    WHERE e.id = ANY(CAST(:ids AS bigint[])) AND e.triage_status <> 'hidden'
      AND NOT EXISTS (SELECT FROM console_studio_items r
                      WHERE r.kind='inbox_receipt' AND r.id=e.id::text)
      AND NOT EXISTS (SELECT FROM room_tasks t WHERE t.room=:room
                      AND t.task_id='vera-inbox-' || e.id::text)
      AND e.id::text NOT IN (
          SELECT ref->>'ref' FROM room_tasks t, jsonb_array_elements(
              CASE WHEN jsonb_typeof(t.refs)='array' THEN t.refs ELSE '[]'::jsonb END) ref
          WHERE t.room=:room AND ref->>'kind'='event' AND ref->>'ref' IS NOT NULL)
    ON CONFLICT (kind, id) DO NOTHING
    RETURNING id
""")


def _since(cfg: Row | None) -> datetime | None:
    if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
        return None
    # fast_since is reset on resumption and would miss the entire pause.
    start = cfg.get("unified_since") or cfg.get("since")
    if not start:
        return None
    dt = datetime.fromisoformat(start)
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


async def _enqueue(ids: list[int], since: datetime) -> int:
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config")
        if not cfg or _since(cfg) != since:
            return 0
        # A legacy batch may have reserved these events before fast dispatch resumed.
        if (cfg.get("until") or "") > st.clock():
            return 0
        ids = [ident for ident in ids if ident not in (cfg.get("ids") or [])]
        if not ids:
            return 0
        result = await db.scalars(_ENQUEUE, {
            "stamp": jobs.stamp(utc_naive_now()), "ids": ids, "room": office_room(),
        })
        count = len(result.all())
        if count:
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
        return count


async def recover_missing_jobs() -> int:
    """Page past excluded rows and revisit late commits on the next pass."""
    since = _since(await st.find("inbox", "config"))
    if since is None:
        return 0
    cutoff = utc_naive_now() - timedelta(days=7)
    boundary = (await st.find("inbox", "recovery") or {}).get("since")
    start = max(since, datetime.fromisoformat(boundary)) if boundary else since
    chats = await repo.work_chats()
    before = None
    count = 0
    while True:
        rows = await repo.events(since=cutoff, missing_job_since=start, before=before, limit=PAGE)
        personal = [r["id"] for r in rows if not linked_history(r) and visible(r) and not work(r, chats)]
        linked = await repo.existing(personal)
        ids = [ident for ident in personal if ident not in linked]
        if ids:
            count += await _enqueue(ids, since)
        if len(rows) < PAGE:
            return count
        before = rows[-1]["at"], rows[-1]["id"]


async def loop() -> None:
    first = True
    cursor = ""
    replies = ""
    reports = ""
    pending = 0
    closing = 0
    again = 0
    while True:
        try:
            if _since(await st.find("inbox", "config")):
                cursor = await delivery_recovery.recover_deliveries(cursor)
        except Exception as exc:
            log.warning("inbox delivery recovery unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                pending = await continuity.restore_pending(pending)
        except Exception as exc:
            log.warning("pending inbox recovery unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                await media_wait.wake_recognized()
        except Exception as exc:
            log.warning("recognised media wake-up unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                await stuck_signal.check()
        except Exception as exc:
            log.warning("stuck inbox signal unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                closing = await continuity.close_clear_answers(closing)
        except Exception as exc:
            log.warning("answered inbox closing unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                replies = await answered.settle_answered(replies)
        except Exception as exc:
            log.warning("answered inbox replies unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                reports = await finance_reports.close_reports(reports)
        except Exception as exc:
            log.warning("project report closing unavailable: %s", type(exc).__name__)
        try:
            if _since(await st.find("inbox", "config")):
                again = await second_pass.requeue_old(again)
        except Exception as exc:
            log.warning("inbox second pass unavailable: %s", type(exc).__name__)
        try:
            count = await recover_missing_jobs()
            if first or count:
                log.info("inbox jobs recovered: %d", count)
        except Exception as exc:
            log.warning("inbox catch-up unavailable: %s", type(exc).__name__)
        try:
            if not first:
                await recovery.recover_one()
        except Exception as exc:
            log.warning("inbox reconciliation unavailable: %s", type(exc).__name__)
        first = False
        await asyncio.sleep(INTERVAL)
