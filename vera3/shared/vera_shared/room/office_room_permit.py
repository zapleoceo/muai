"""Authorize one ordinary owner notice without publishing the report to the Room."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.room.office_notice import OPEN_STATES, _report
from vera_shared.room.office_room_attestation import parse_room_permit
from vera_shared.text_limits import MAX_TEXT_CHARS


def private_permit_cutover() -> datetime | None:
    if not flags.on("OFFICE_NOTICE_ROOM_PERMITS"):
        return None
    stamp = flags.text("OFFICE_NOTICE_CUTOVER_UTC").strip()
    if not stamp:
        return None
    cutoff = datetime.fromisoformat(stamp)
    if cutoff.tzinfo is None:
        raise ValueError("private permit cutoff requires timezone")
    return cutoff.astimezone(UTC)


async def _prior(db: AsyncSession, request: str, fingerprint: bytes) -> dict[str, Any] | None:
    row = (await db.execute(text("""
        SELECT p.fingerprint,p.event_id,n.state FROM office_notice_permits p
        LEFT JOIN office_notice n ON n.event_id=p.event_id WHERE p.request_id=:request
    """), {"request": request})).mappings().one_or_none()
    if row is None:
        return None
    if row["fingerprint"] != fingerprint:
        raise ValueError("closure permit request already used with different payload")
    return {"event_id": row["event_id"], "state": row["state"] or "superseded", "deduped": True}


async def stage_room_permit(*, agent: str, task_id: str, message_id: str, body: str) -> dict[str, Any]:
    """Write only a private permit, never a Room message or a Telegram send."""
    if agent != "dot":
        raise ValueError("owner coordinator only")
    since = private_permit_cutover()
    if since is None:
        raise ValueError("private closure permits are disabled")
    if not 1 <= len(task_id) <= 128 or not 1 <= len(message_id) <= 128 or len(body) > MAX_TEXT_CHARS:
        raise ValueError("invalid closure permit envelope")
    try:
        return await _write_permit(since, task_id, message_id, body)
    except SQLAlchemyError:
        raise ValueError("private closure permit storage unavailable") from None


async def _write_permit(since: datetime, task_id: str, message_id: str, body: str) -> dict[str, Any]:
    fingerprint = hashlib.sha256(f"{task_id}\0{body}".encode()).digest()
    async with get_session() as db:
        exists = await db.scalar(text("SELECT to_regclass('office_notice_permits') IS NOT NULL"))
        if not exists:
            raise ValueError("private closure permit migration is required")
        if prior := await _prior(db, message_id, fingerprint):
            return prior
        now = (await db.scalar(text("SELECT clock_timestamp()"))).astimezone(UTC)
        permit = parse_room_permit(body, message_id, now)
        row = (await db.execute(text("""
            SELECT n.attempts,n.body,n.state,n.room_allow_after,n.permit_until,e.data->>'owner_result' AS authored
            FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
            JOIN room_tasks t ON t.room=e.room AND t.task_id=n.task_id
            WHERE n.event_id=:event AND n.task_id=:task AND e.room='main'
            AND e.task_id=n.task_id AND e.kind='done' AND t.status='done'
            AND e.at>=:cut AND e.at<=:verified AND t.task_id NOT LIKE 'help-%'
            AND NOT (COALESCE(e.data,'{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
            AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=n.task_id)
            AND NOT EXISTS (SELECT 1 FROM room_task_events a WHERE a.room=e.room
                 AND a.task_id=e.task_id AND a.kind='delegated_attestation')
            AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                 WHERE r->>'kind' IN ('voice_event','voice_command'))
            AND NOT EXISTS (SELECT 1 FROM room_task_events x WHERE x.room=e.room
                 AND x.task_id=e.task_id AND x.kind='done' AND x.id>e.id)
            FOR UPDATE OF n
        """), {"event": permit.event_id, "task": task_id, "cut": since.replace(tzinfo=None),
               "verified": permit.verified_at.replace(tzinfo=None)})).mappings().one_or_none()
        if row is None:
            raise ValueError("no eligible closure for this permit")
        if prior := await _prior(db, message_id, fingerprint):
            return prior
        now = (await db.scalar(text("SELECT clock_timestamp()"))).astimezone(UTC)
        ready_and_expired = (row["state"] == "ready" and row["permit_until"] is not None
                             and row["permit_until"] <= now)
        if (not ready_and_expired and row["state"] not in OPEN_STATES - {"ready"}):
            raise ValueError("closure already permitted or not eligible for retry")
        if (row["attempts"] >= 3 or permit.attempt != row["attempts"] + 1
                or permit.allow_until <= now):
            raise ValueError("wrong attempt or expired permit")
        verified = permit.verified_at.replace(tzinfo=None)
        if row["room_allow_after"] is not None and verified <= row["room_allow_after"]:
            raise ValueError("a newer hold or permit exists")
        rendered = _report(permit.result, row["authored"])
        if row["body"] is not None and rendered != row["body"]:
            raise ValueError("a prepared report is immutable")
        inserted = await db.scalar(text("""
            INSERT INTO office_notice_permits(request_id,event_id,fingerprint,verified_at)
            VALUES (:request,:event,:fingerprint,:verified)
            ON CONFLICT (request_id) DO NOTHING RETURNING event_id
        """), {"request": message_id, "event": permit.event_id, "fingerprint": fingerprint,
               "verified": verified})
        if inserted is None:
            raise ValueError("private permit request is already in use")
        await db.execute(text("""
            UPDATE office_notice SET state='ready',body=:rendered,permit_until=:until,
                room_allow_after=:verified WHERE event_id=:event
        """), {"event": permit.event_id, "rendered": rendered, "until": permit.allow_until,
               "verified": verified})
        return {"event_id": permit.event_id, "state": "ready", "deduped": False}
