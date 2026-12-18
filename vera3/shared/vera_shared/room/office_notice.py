"""Owner-only ordinary closure dispatch. No scan or backfill of historic done events."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, DateTime, String, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.redact import redact_secrets
from vera_shared.room.office_report import closure_report
from vera_shared.timeutil import utc_naive_now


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


async def claim_notice(since: datetime, target: tuple[int, int, int] | None = None
                       ) -> tuple[int, str, datetime | None] | None:
    """Берёт один отчёт и до отправки записывает адресата (аккаунт, чат, бот) и время намерения."""
    account, chat, bot = target or (None, None, None)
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
            UPDATE office_notice n SET state='sending',attempts=n.attempts+1,account_id=:acc,chat_id=:chat,
                   bot_id=:bot,sent_at=clock_timestamp() AT TIME ZONE 'UTC'
              FROM picked p WHERE n.event_id=p.event_id
            RETURNING n.event_id,n.body,n.permit_until
        """), {"cut": since.astimezone(UTC).replace(tzinfo=None), "acc": account, "chat": chat, "bot": bot})).one_or_none()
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


GRACE = timedelta(seconds=120)


async def notice_origin(*, account_id: int, bot_id: int, message_id: int | None, at: datetime,
                        now: datetime | None = None) -> str | None:
    """Журнал доставки: «echo» — входящее есть отправленный нами отчёт, «wait» — отправка идёт и квитанции
    ещё нет, None — не наше.

    Ищем только в своём пространстве: тот же аккаунт получателя, личный чат с тем же ботом и тот же бот.
    «echo» требует подтверждённую отправку с тем же номером сообщения. «wait» — запись о намерении
    того же адресата без квитанции, созданную не раньше чем за GRACE до проверки и рядом по времени с
    входящим. Текст сообщений не сравниваем. Ничего не пишем.
    """
    now = now or utc_naive_now()
    async with get_session() as db:
        probe = ("SELECT to_regclass('office_notice') IS NOT NULL" if db.bind.dialect.name == "postgresql"
                 else "SELECT count(*) FROM sqlite_master WHERE name='office_notice'")
        if not await db.scalar(text(probe)):
            return None
        rows = (await db.execute(text("""
            SELECT state,message_id,sent_at FROM office_notice
             WHERE account_id=:acc AND chat_id=:acc AND bot_id=:bot AND state IN ('sending','sent')
        """).columns(state=String, message_id=BigInteger, sent_at=DateTime), {"acc": account_id, "bot": bot_id})).all()
    if message_id is not None and any(state == "sent" and mid == message_id for state, mid, _ in rows):
        return "echo"
    if any(state == "sending" and mid is None and sent_at is not None and now - sent_at < GRACE
           and abs(at - sent_at) <= GRACE for state, mid, sent_at in rows):
        return "wait"
    return None
