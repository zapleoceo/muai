"""До какого id журнал можно читать по курсору, пока рядом пишут другие транзакции.

BIGSERIAL выдаёт id до коммита: запись 2 бывает видна раньше записи 1. Писатели друг друга
не ждут, поэтому читатель сам останавливается перед id, который ещё может появиться.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def announce(db: AsyncSession, table: str) -> None:
    """Писатель до INSERT отмечает уже выданный id: его собственные будут больше.

    Общий замок (таблица, id) до конца транзакции: никого не ждёт и виден в pg_locks."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("""
            SELECT pg_advisory_xact_lock_shared(
                CAST(CAST(CAST(:table AS text) AS regclass) AS integer),
                CAST(COALESCE(pg_sequence_last_value(
                    CAST(pg_get_serial_sequence(:table, 'id') AS regclass)), 0) AS integer))
        """), {"table": table})


async def settled(db: AsyncSession, table: str, high: int) -> int:
    """Наибольший id не выше `high`, до которого ничего нового уже не появится.

    `high` читается отдельным запросом раньше, строки позже: тогда всё, что было не
    закоммичено до `high`, либо видно в pg_locks, либо уже попадёт в чтение (READ COMMITTED).
    Писатель без отметки (`announce`) закрывает журнал целиком: его id неизвестны."""
    if db.get_bind().dialect.name != "postgresql":
        return high
    mark = await db.scalar(text("""
        WITH held AS MATERIALIZED (
            SELECT pid, locktype, relation, mode, classid, objid, objsubid FROM pg_locks
            WHERE granted AND pid <> pg_backend_pid()
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
        ), journal AS (
            SELECT CAST(CAST(CAST(:table AS text) AS regclass) AS oid) AS id
        ), marks AS (
            SELECT pid, min(CAST(objid AS bigint)) AS mark FROM held, journal
            WHERE locktype = 'advisory' AND objsubid = 2 AND classid = journal.id GROUP BY pid
        )
        SELECT min(COALESCE(marks.mark, 0))
        FROM held CROSS JOIN journal LEFT JOIN marks ON marks.pid = held.pid
        WHERE locktype = 'relation' AND relation = journal.id AND mode = 'RowExclusiveLock'
    """), {"table": table})
    return high if mark is None else min(high, mark)
