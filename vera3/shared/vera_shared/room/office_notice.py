"""Owner-only ordinary closure dispatch. No scan or backfill of historic done events."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.redact import redact_secrets
from vera_shared.room.office_report import closure_report


def _report(title: str, result: str, check: str, start: str, end: datetime, spent: str) -> str:
    fields = [v.strip() for v in (title, result, check, start, spent)]
    if not all(fields) or any(len(v) > 500 for v in fields):
        raise ValueError("report fields must contain 1–500 characters")
    title, result, check, start, spent = fields
    return redact_secrets(f"✅ {title}\nРезультат: {result}\nЯк перевірити: {check}\n"
                          f"Початок: {start} · Готово (UTC): {end:%Y-%m-%d %H:%M}\n"
                          f"Витрачено: {spent}")


async def prepare_automatic_notice(db: AsyncSession, *, event_id: int, task_id: str, body: str) -> None:
    """Promote only the fresh row inserted by the ordinary-done trigger in this transaction."""
    await db.execute(text("""
        UPDATE office_notice SET state='ready', body=:body, permit_until=NULL
        WHERE event_id=:event AND task_id=:task AND state='pending'
          AND attempts=0 AND message_id IS NULL AND body IS NULL
    """), {"event": event_id, "task": task_id, "body": body})


async def queue_closure_report(db: AsyncSession, task: RoomTaskRow, event: RoomTaskEventRow) -> None:
    """No backfill. A NULL deadline on ready means automatic, including overnight."""
    if event.room != "main" or event.kind != "done" or event.task_id.startswith("help-"):
        return
    if db.get_bind().dialect.name != "postgresql":
        return
    if not await db.scalar(text("SELECT to_regclass('office_notice') IS NOT NULL")):
        return
    first = await db.scalar(select(func.min(RoomTaskEventRow.at)).where(
        RoomTaskEventRow.room == event.room, RoomTaskEventRow.task_id == event.task_id,
        RoomTaskEventRow.kind == "claimed", RoomTaskEventRow.id < event.id,
    ))
    body = closure_report(task, event, first)
    await prepare_automatic_notice(db, event_id=event.id, task_id=event.task_id, body=body)


async def manage_notice(*, agent: str, task_id: str, event_id: int, action: str,
                        result: str, check: str, start: str, spent: str) -> dict[str, Any]:
    """Inspect, permit, or withdraw one new verified closure; no arbitrary recipient."""
    if agent != "dot" or action not in {"status", "allow", "hold"}:
        raise ValueError("owner coordinator only")
    async with get_session() as db:
        if not await db.scalar(text("SELECT to_regclass('office_notice') IS NOT NULL")):
            return {"state": "migration_required"}
        row = (await db.execute(text("""
            SELECT n.attempts,n.state,n.message_id,n.body,n.permit_until,e.at,t.title,t.status
              FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
              JOIN room_tasks t ON t.room=e.room AND t.task_id=n.task_id
             WHERE n.task_id=:task AND n.event_id=:id AND e.room='main' FOR UPDATE OF n
        """), {"task": task_id, "id": event_id})).mappings().one_or_none()
        if row is None:
            return {"state": "not_queued"}
        state = row["state"]
        automatic = state == "ready" and row["permit_until"] is None
        if automatic or action == "status" or state not in {"pending", "ready", "rejected"}:
            return {"state": state, "message_id": row["message_id"]}
        if action == "hold":
            room_permits = await db.scalar(text("""
                SELECT EXISTS (SELECT 1 FROM pg_attribute
                    WHERE attrelid=to_regclass('office_notice')
                    AND attname='room_allow_after' AND NOT attisdropped)
            """))
            hold_stamp = ",room_allow_after=clock_timestamp() AT TIME ZONE 'UTC'" if room_permits else ""
            await db.execute(text("UPDATE office_notice SET state='pending',permit_until=NULL"
                                  + hold_stamp + " WHERE event_id=:id"), {"id": event_id})
            return {"state": "pending"}
        if row["attempts"] >= 3:
            raise ValueError("definite-rejection limit reached")
        if row["status"] != "done":
            raise ValueError("task is not done")
        body = _report(row["title"] or task_id, result, check, start, row["at"], spent)
        if row["body"] is not None and row["body"] != body:
            raise ValueError("a prepared report is immutable")
        await db.execute(text("UPDATE office_notice SET state='ready',body=:body, "
                              "permit_until=now()+interval '10 minutes' WHERE event_id=:id"),
                         {"body": body, "id": event_id})
        return {"state": "ready"}


async def claim_notice(since: datetime) -> tuple[int, str, datetime | None] | None:
    if since.tzinfo is None:
        raise ValueError("an explicit timezone is required")
    async with get_session() as db:
        row = (await db.execute(text("""
            WITH picked AS (
                SELECT n.event_id FROM office_notice n JOIN room_task_events e ON e.id=n.event_id
                JOIN room_tasks t ON t.task_id=n.task_id AND t.room=e.room
                WHERE n.state='ready' AND n.attempts<3 AND t.status='done'
                AND n.body IS NOT NULL AND n.message_id IS NULL
                AND ((n.permit_until IS NULL AND n.attempts=0)
                     OR n.permit_until>clock_timestamp() + interval '1 second')
                AND e.at>=:cut AND e.room='main' AND e.kind='done' AND e.task_id=n.task_id
                AND NOT (COALESCE(e.data,'{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
                AND t.task_id NOT LIKE 'help-%'
                AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=n.task_id)
                AND NOT EXISTS (SELECT 1 FROM room_task_events a WHERE a.room=e.room
                     AND a.task_id=e.task_id AND a.kind='delegated_attestation')
                AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                     WHERE r->>'kind' IN ('voice_event','voice_command'))
                AND NOT EXISTS (SELECT 1 FROM room_task_events x WHERE x.room=e.room
                     AND x.task_id=e.task_id AND x.kind='done' AND x.id>e.id)
                ORDER BY n.event_id LIMIT 1 FOR UPDATE OF n SKIP LOCKED)
            UPDATE office_notice n SET state='sending',attempts=n.attempts+1 FROM picked p WHERE n.event_id=p.event_id
            RETURNING n.event_id,n.body,n.permit_until
        """), {"cut": since.astimezone(UTC).replace(tzinfo=None)})).one_or_none()
        return (row[0], row[1], row[2]) if row else None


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
            SELECT event_id,state,attempts,message_id FROM office_notice WHERE task_id=:task
        """), {"task": task_id})).mappings().one_or_none()
        return dict(row) if row else None


async def sent_notice(message_id: int | None, body: str) -> bool:
    """Журнал доставки: это сообщение наш бот отправил (или уже начал отправлять) как отчёт о закрытии.

    По номеру сообщения — только подтверждённая отправка. По полному тексту отчёта — ещё и `sending`
    и `unknown`: запись о намерении появляется до отправки, поэтому входящее, пришедшее раньше квитанции,
    всё равно находит её. Ничего не пишем и не меняем.
    """
    body = body.strip()
    if not body and not message_id:
        return False
    async with get_session() as db:
        probe = ("SELECT to_regclass('office_notice') IS NOT NULL" if db.bind.dialect.name == "postgresql"
                 else "SELECT count(*) FROM sqlite_master WHERE name='office_notice'")
        if not await db.scalar(text(probe)):
            return False
        return bool(await db.scalar(text("""
            SELECT 1 FROM office_notice WHERE (state='sent' AND message_id=:mid)
               OR (state IN ('sending','sent','unknown') AND :body<>'' AND body=:body) LIMIT 1
        """), {"mid": message_id, "body": body}))
