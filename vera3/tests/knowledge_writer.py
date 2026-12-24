"""Приём событий отдельным процессом для репетиции очереди знаний: вставка и разбор, миллисекунды на операцию."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime

import asyncpg

INSERT = ("INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata,"
          " occurred_at, triage_status, importance) VALUES ('vera_chat', $1, 'dima', 'generic', $2, '[]', '{}',"
          " $3, 'pending', 40) RETURNING id")


async def main(dsn: str, seconds: float, prefix: str) -> None:
    db, spent, errors, number = await asyncpg.connect(dsn), [], [], 0
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        number += 1
        for step in ("insert", "triage"):
            started = time.perf_counter()
            try:
                if step == "insert":
                    row = await db.fetchval(INSERT, f"{prefix}-{number}", "Привет, встречаемся в шесть. " * 20,
                                            datetime.now(UTC).replace(tzinfo=None))
                else:
                    await db.execute("UPDATE events SET triage_status = 'done', importance = 50 WHERE id = $1", row)
            except asyncpg.PostgresError as error:
                errors.append(type(error).__name__)
                break
            spent.append((time.perf_counter() - started) * 1000)
        await asyncio.sleep(0.03)
    await db.close()
    spent.sort()
    at = {f"p{p}": round(spent[int(len(spent) * p / 100)], 2) for p in (50, 95, 99)}
    print(json.dumps({"count": len(spent), "errors": errors, "max": round(spent[-1], 1), **at}))


asyncio.run(main(sys.argv[1], float(sys.argv[2]), sys.argv[3]))
