"""SQL дозаполнения ключей цепочки: какие письма без thread_id и запись найденного."""
from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from vera_shared.db.engine import get_session

#: Пишем только недостающие ключи: живой приёмник мог успеть записать свои.
_APPLY = text("UPDATE events SET metadata = CAST(:fields AS jsonb) || metadata "
              "WHERE id = :id AND source = 'gmail' AND NOT (metadata ? 'thread_id')")


@dataclass(frozen=True)
class Pending:
    id: int
    account: str
    source_event_id: str


async def accounts_missing() -> dict[str, int]:
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT account, count(*) FROM events WHERE source = 'gmail' "
            "AND NOT (metadata ? 'thread_id') GROUP BY account"))
        return {r[0]: r[1] for r in rows if r[0]}


async def load_missing(account: str, after_id: int, limit: int) -> list[Pending]:
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT id, account, source_event_id FROM events WHERE source = 'gmail' "
            "AND account = :acc AND id > :after AND NOT (metadata ? 'thread_id') "
            "ORDER BY id LIMIT :lim"), {"acc": account, "after": after_id, "lim": limit})
        return [Pending(r[0], r[1], r[2]) for r in rows]


async def apply_fields(updates: list[tuple[int, dict[str, str]]]) -> int:
    if not updates:
        return 0
    async with get_session() as s:
        done = 0
        for event_id, fields in updates:
            res = await s.execute(_APPLY, {"id": event_id, "fields": json.dumps(fields)})
            done += res.rowcount or 0
        await s.commit()
        return done
