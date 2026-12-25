"""Owner-only ordinary closure dispatch. No scan or backfill of historic done events."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.owner_mail import box
from vera_shared.room.office_report import owner_result_text
from vera_shared.room.office_source import task_original_link
from vera_shared.room.task_number import task_number

_MAIL_STATE = {"pending": "queued"}
#: Ordinary closures only: voice requests and attested results have their own answer to the owner.
ORDINARY = """
                AND NOT (COALESCE(e.data,'{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
                AND t.task_id NOT LIKE 'help-%'
                AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=n.task_id)
                AND NOT EXISTS (SELECT 1 FROM room_task_events a WHERE a.room=e.room
                     AND a.task_id=e.task_id AND a.kind='delegated_attestation')
                AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                     WHERE r->>'kind' IN ('voice_event','voice_command'))
                AND NOT EXISTS (SELECT 1 FROM room_task_events x WHERE x.room=e.room
                     AND x.task_id=e.task_id AND x.kind='done' AND x.id>e.id)
"""
#: Not told yet: the coordinator may still release or stop the report.
OPEN_STATES = frozenset({"pending", "ready", "rejected", "digest", "closed"})


async def digest_ready(db: AsyncSession) -> bool:
    """Migration 144 is applied. Before it the closures wait in `pending` and nothing is lost."""
    return bool(await db.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('office_notice')
                       AND attname='mail_key' AND NOT attisdropped)""")))


def _report(result: str, authored: str | None) -> str:
    approved = owner_result_text(result)
    if authored is not None and approved != authored:
        raise ValueError("Use the closing executor's exact owner_result")
    return "✅ " + approved


async def manage_notice(*, agent: str, task_id: str, event_id: int, action: str,
                        result: str, check: str, start: str, spent: str) -> dict[str, Any]:
    """Inspect, permit, or withdraw one new verified closure; no arbitrary recipient."""
    _ = check, start, spent  # Legacy arguments are accepted but never included in the message.
    if agent != "dot" or action not in {"status", "allow", "hold"}:
        raise ValueError("owner coordinator only")
    async with get_session() as db:
        if not await db.scalar(text("SELECT to_regclass('office_notice') IS NOT NULL")):
            return {"state": "migration_required"}
        row = (await db.execute(text("""
            SELECT n.attempts,n.state,n.message_id,n.body,n.permit_until,e.data->>'owner_result' AS authored,t.status
              FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
              JOIN room_tasks t ON t.room=e.room AND t.task_id=n.task_id
             WHERE n.task_id=:task AND n.event_id=:id AND e.room='main' FOR UPDATE OF n
        """), {"task": task_id, "id": event_id})).mappings().one_or_none()
        if row is None:
            return {"state": "not_queued"}
        state = row["state"]
        automatic = state == "ready" and row["permit_until"] is None
        if automatic or action == "status" or state not in OPEN_STATES:
            return {"state": state, "message_id": row["message_id"]}
        if action == "hold":
            room_permits = await db.scalar(text("""
                SELECT EXISTS (SELECT 1 FROM pg_attribute
                    WHERE attrelid=to_regclass('office_notice')
                    AND attname='room_allow_after' AND NOT attisdropped)
            """))
            hold_stamp = ",room_allow_after=clock_timestamp() AT TIME ZONE 'UTC'" if room_permits else ""
            held = "closed" if await digest_ready(db) else "pending"  # a held report stays out of the digest
            reason = ",reason='Остановлено координатором'" if held == "closed" else ""
            await db.execute(text("UPDATE office_notice SET state=:held,permit_until=NULL"
                                  + reason + hold_stamp + " WHERE event_id=:id"), {"held": held, "id": event_id})
            return {"state": held}
        if row["attempts"] >= 3:
            raise ValueError("definite-rejection limit reached")
        if row["status"] != "done":
            raise ValueError("task is not done")
        body = _report(result, row["authored"])
        if row["body"] is not None and row["body"] != body:
            raise ValueError("a prepared report is immutable")
        await db.execute(text("UPDATE office_notice SET state='ready',body=:body, "
                              "permit_until=now()+interval '10 minutes' WHERE event_id=:id"),
                         {"body": body, "id": event_id})
        return {"state": "ready"}


async def claim_notice(since: datetime) -> tuple[int, str, datetime | None, str, str | None, int] | None:
    if since.tzinfo is None:
        raise ValueError("an explicit timezone is required")
    async with get_session() as db:
        row = (await db.execute(text("""
            WITH retired AS (
                UPDATE office_notice SET state='pending',body=NULL
                WHERE state='ready' AND permit_until IS NULL AND attempts=0 AND message_id IS NULL
            ), picked AS (
                SELECT n.event_id,t.refs FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
                JOIN room_tasks t ON t.task_id=n.task_id AND t.room=e.room
                WHERE n.state='ready' AND n.attempts<3 AND t.status='done'
                AND n.body IS NOT NULL AND n.message_id IS NULL
                AND n.permit_until>clock_timestamp() + interval '1 second'
                AND e.at>=:cut AND e.room='main' AND e.kind='done' AND e.task_id=n.task_id
                """ + ORDINARY + """
                ORDER BY n.event_id LIMIT 1 FOR UPDATE OF n SKIP LOCKED)
            UPDATE office_notice n SET state='sending',attempts=n.attempts+1 FROM picked p WHERE n.event_id=p.event_id
            RETURNING n.event_id,n.body,n.permit_until,n.task_id,p.refs
        """), {"cut": since.astimezone(UTC).replace(tzinfo=None)})).one_or_none()
        if row is None:
            return None
        original = await task_original_link(db, "main", row[3], row[4])
        number = await task_number(db, "main", row[3])
        return row[0], row[1], row[2], row[3], original, number or row[0]


async def settle_notice(event_id: int, state: str, receipt: int | None = None) -> None:
    if (state not in {"sent", "rejected", "unknown"}
            or (state == "sent" and not (type(receipt) is int and receipt > 0))
            or (state != "sent" and receipt is not None)):
        raise ValueError("invalid receipt")
    async with get_session() as db:
        await db.execute(text("UPDATE office_notice SET state=:state,message_id=:receipt "
                              "WHERE event_id=:id AND state='sending'"),
                         {"state": state, "receipt": receipt, "id": event_id})


async def notice_status(task_id: str) -> dict[str, Any] | None:
    """Read only receipt/state, without reading the report or Telegram recipient."""
    async with get_session() as db:
        if db.bind.dialect.name != 'postgresql' or not await db.scalar(text("SELECT to_regclass('office_notice') IS NOT NULL")):
            return None
        row = (await db.execute(text("""
            SELECT event_id,state,attempts,message_id,to_jsonb(office_notice)->>'mail_key' AS mail_key
              FROM office_notice WHERE task_id=:task
        """), {"task": task_id})).mappings().one_or_none()
        if row is None:
            return None
        found = dict(row)
        mail = await db.get(ConsoleStudioItemRow, (box.KIND, key)) if (key := found.pop("mail_key")) else None
        if mail is not None:  # the receipt is with the outgoing message
            found |= {"state": _MAIL_STATE.get(mail.body["state"], mail.body["state"]),
                      "attempts": mail.body["attempts"], "message_id": mail.body.get("message_id")}
        return found
