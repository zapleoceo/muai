"""Consume trusted Room attestations without broadening the Telegram sender."""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.room.office_notice import _report
from vera_shared.room.office_room_attestation import DESTINATION, ID_PREFIX, parse_room_permit

log = logging.getLogger(__name__)


async def import_room_permits(since: datetime) -> int:
    if since.tzinfo is None:
        raise ValueError("an explicit timezone is required")
    handled = 0
    async with get_session() as db:
        now = (await db.scalar(text("SELECT clock_timestamp()"))).astimezone(UTC)
        rows = (await db.execute(text("""
            SELECT n.event_id,n.task_id,n.attempts,n.body,n.room_allow_after,t.title,e.at,
                   m.created_at,m.body AS permit,m.message_id
            FROM office_notice n
            JOIN room_task_events e ON e.id=n.event_id AND e.room='main' AND e.kind='done'
            JOIN room_tasks t ON t.room=e.room AND t.task_id=n.task_id AND t.status='done'
            JOIN LATERAL (
                SELECT x.created_at,x.message_id,x.body FROM room_messages x
                WHERE x.room='main' AND x.from_agent='dot' AND x.to_agent=:dest
                AND x.status='request' AND x.task_id=n.task_id AND x.in_reply_to IS NULL
                AND x.message_id LIKE :id_prefix || n.event_id || '-' || (n.attempts+1) || '-%'
                AND x.created_at >= e.at AND x.created_at <= :now_naive
                AND x.created_at > :now_naive - interval '10 minutes'
                AND (n.room_allow_after IS NULL OR x.created_at > n.room_allow_after)
                ORDER BY x.created_at DESC, x.id DESC LIMIT 1
            ) m ON true
            WHERE n.attempts<3 AND e.at>=:cut AND (
                n.state IN ('pending','rejected') OR
                (n.state='ready' AND n.permit_until<=:now_utc))
            AND e.task_id=n.task_id AND t.task_id NOT LIKE 'help-%'
            AND NOT (COALESCE(e.data,'{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
            AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=n.task_id)
            AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                 WHERE r->>'kind' IN ('voice_event','voice_command'))
            AND NOT EXISTS (SELECT 1 FROM room_task_events x WHERE x.room=e.room
                 AND x.task_id=e.task_id AND x.kind='done' AND x.id>e.id)
            ORDER BY n.event_id LIMIT 20 FOR UPDATE OF n SKIP LOCKED
        """), {"cut": since.astimezone(UTC).replace(tzinfo=None),
               "now_naive": now.replace(tzinfo=None), "now_utc": now,
               "dest": DESTINATION, "id_prefix": ID_PREFIX})).mappings().all()
        for row in rows:
            body = None
            try:
                permit = parse_room_permit(row["permit"], row["message_id"],
                                           row["created_at"].replace(tzinfo=UTC))
                if (permit.event_id == row["event_id"] and permit.attempt == row["attempts"] + 1
                        and permit.allow_until > now):
                    candidate = _report(row["title"] or row["task_id"], permit.result,
                                        permit.check, permit.start, row["at"], permit.spent)
                    if row["body"] is None or row["body"] == candidate:
                        body = candidate
            except ValueError:
                log.warning("invalid Office closure permit for event %s", row["event_id"])
            await db.execute(text("UPDATE office_notice SET room_allow_after=:permit_at "
                                  "WHERE event_id=:event"), {
                "permit_at": row["created_at"], "event": row["event_id"]})
            if body is None:
                continue
            await db.execute(text("""
                UPDATE office_notice SET state='ready',body=:body,permit_until=:until
                WHERE event_id=:event
            """), {"event": row["event_id"], "body": body, "until": permit.allow_until})
            handled += 1
    return handled
