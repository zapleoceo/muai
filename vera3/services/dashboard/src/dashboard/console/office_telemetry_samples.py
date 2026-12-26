"""Замеры размера очереди Офиса раз в 5 минут, их история и итоги периода; только числа."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

from dashboard.console.office_telemetry_current import _current, _tasks
from dashboard.console.office_telemetry_timing import at_iso

SNAPSHOT_KIND = "office_telemetry_snapshot"
SAMPLE_SECONDS = 300


def _snapshot_id(room: str, at: datetime) -> str:
    boundary = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
    return f"{room}:{at_iso(boundary)}"


async def record_queue_sample(db: AsyncSession, room: str, at: datetime) -> None:
    """Record one observation per five minutes; never fill missed buckets."""
    current = await _current(db, room, at, await _tasks(db, room, None))
    payload = {
        "at": at_iso(at),
        "inbox": current["inbox"]["total"],
        "tasks": current["tasks"]["total"],
    }
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    await db.execute(
        insert(Item)
        .values(kind=SNAPSHOT_KIND, id=_snapshot_id(room, at), body=payload)
        .on_conflict_do_nothing(index_elements=[Item.kind, Item.id])
    )
    await db.execute(
        delete(Item).where(
            Item.kind == SNAPSHOT_KIND,
            Item.id >= f"{room}:",
            Item.id < _snapshot_id(room, at - timedelta(days=31)),
        )
    )


async def _history(
    db: AsyncSession, room: str, start: datetime, now: datetime
) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(Item.body)
        .where(
            Item.kind == SNAPSHOT_KIND,
            Item.id.between(_snapshot_id(room, start), _snapshot_id(room, now)),
        )
        .order_by(Item.id)
    )
    return [row for row in rows if at_iso(start) <= row["at"] <= at_iso(now)]


def _period_metrics(
    history: list[dict[str, Any]], inbox: list[dict[str, Any]],
    task_flow: list[dict[str, Any]], start: datetime, now: datetime, limited: bool,
) -> dict[str, Any]:
    first, last = (history[0], history[-1]) if history else (None, None)
    step = timedelta(seconds=SAMPLE_SECONDS * 1.5)
    stamps = [datetime.fromisoformat(row["at"]).replace(tzinfo=None) for row in history]
    gaps = sum(b - a > step for a, b in zip(stamps, stamps[1:], strict=False))
    coverage = "none"
    if len(stamps) == 1:
        coverage = "single"
    elif stamps:
        coverage = ("continuous" if not gaps and stamps[0] - start <= step
                    and now - stamps[-1] <= step else "partial")
    tasks = Counter()
    for row in task_flow:
        tasks.update(row["counts"])
    return {
        "first": first["at"] if first else None, "last": last["at"] if last else None,
        "gaps": gaps, "coverage": coverage, "flow_limited": limited,
        "inbox": {
            "delta": last["inbox"] - first["inbox"] if len(history) >= 2 else None,
            "arrived": sum(sum(row["counts"].values()) for row in inbox),
        },
        "tasks": {
            "delta": last["tasks"] - first["tasks"] if len(history) >= 2 else None,
            "created": tasks["created"], "done": tasks["done"], "cancelled": tasks["cancelled"],
        },
    }
