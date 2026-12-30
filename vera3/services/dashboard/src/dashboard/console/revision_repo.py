"""Shared cache for the watchdog worker and dashboard. Never extends a task lease."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.revision_snapshot import Pair, Snapshot, read_snapshots

from dashboard.console.task_links import Key, Link, bindings


async def snapshots(db: AsyncSession, links: list[Link]) -> dict[Pair, Snapshot]:
    return await read_snapshots(db, {(link.repo, link.number) for link in links})


async def pending(before: datetime) -> list[tuple[Pair, frozenset[Key]]]:
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(Task.status.not_in(("done", "cancelled")))))
        targets: dict[Pair, set[Key]] = {}
        for key, group in (await bindings(db, rows)).items():
            for link in group:
                targets.setdefault((link.repo, link.number), set()).add(key)
        known = await read_snapshots(db, targets.keys())

    def attempted(pair: Pair) -> datetime:
        return known[pair].attempted if pair in known else datetime.min

    due = sorted((p for p in targets if attempted(p) <= before), key=lambda p: (attempted(p), p))
    return [(p, frozenset(targets[p])) for p in due]


async def save(pair: Pair, now: datetime, facts: dict | None, candidates: frozenset[Key]) -> None:
    async with get_session() as db:
        row = await db.get(Snapshot, pair, with_for_update=True)
        if not row:
            row = Snapshot(repo=pair[0], number=pair[1])
            db.add(row)
        elif row.attempted >= now:
            return
        previous = row.facts or {}
        if (facts and previous.get("release") == "deployed" and previous.get("sha") == facts.get("sha")
                and facts.get("state") == "merged" and facts.get("release") in ("merged", "running", "failed")):
            # A later master rollout does not undo this PR's verified deployment.
            # Keep the status shown on the board, but not a fresh deployment receipt.
            fields = ("release", "deploy_run", "tip", "deploy_activity")
            facts = {**facts, **{key: previous[key] for key in fields if key in previous}}
        row.attempted = now
        if facts:
            row.checked, row.facts = now, facts
        await db.commit()
