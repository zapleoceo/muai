"""Shared cache for the watchdog worker and dashboard. Never extends a task lease."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.revision_snapshot import Pair, Snapshot, read_snapshots
from vera_shared.room.task_events import record_event

from dashboard.console.task_links import Link, bindings


def _state(facts: dict | None) -> tuple:
    facts = facts or {}
    fields = ("sha", "state", "ci", "ci_run", "review", "release", "deploy_run", "tip", "revert_sha")
    activity = [facts.get(key) or {} for key in ("ci_activity", "deploy_activity")]
    return tuple(facts.get(key) for key in fields) + tuple(
        (run.get("status"), run.get("conclusion")) for run in activity)


async def _signal(db: AsyncSession, pair: Pair, now: datetime) -> None:
    rows = list(await db.scalars(select(Task).where(Task.status.not_in(("done", "cancelled")))))
    for (room, task_id), links in (await bindings(db, rows)).items():
        if any((link.repo, link.number) == pair for link in links):
            await record_event(db, room=room, task_id=task_id, kind="metadata_updated", agent="office_dashboard",
                               source_kind="service", at=now, data={"action": "git_revision_changed",
                                                                  "repo": pair[0], "pr": pair[1]})


async def snapshots(db: AsyncSession, links: list[Link]) -> dict[Pair, Snapshot]:
    return await read_snapshots(db, {(link.repo, link.number) for link in links})


async def pending(before: datetime) -> list[Pair]:
    async with get_session() as db:
        rows = list(await db.scalars(select(Task).where(Task.status.not_in(("done", "cancelled")))))
        links = [link for group in (await bindings(db, rows)).values() for link in group]
        known = await snapshots(db, links)
        pairs = {(link.repo, link.number) for link in links}

    def attempted(pair: Pair) -> datetime:
        return known[pair].attempted if pair in known else datetime.min

    return sorted((p for p in pairs if attempted(p) <= before), key=lambda p: (attempted(p), p))


async def save(pair: Pair, now: datetime, facts: dict | None) -> None:
    async with get_session() as db:
        row = await db.get(Snapshot, pair, with_for_update=True)
        if not row:
            row = Snapshot(repo=pair[0], number=pair[1])
            db.add(row)
        elif row.attempted >= now:
            return
        expires = row.checked + timedelta(minutes=15) if row.checked else None
        previous = row.facts or {}
        if (facts and previous.get("release") == "deployed" and previous.get("sha") == facts.get("sha")
                and facts.get("state") == "merged" and facts.get("release") in ("merged", "running", "failed")):
            # A later master rollout does not undo this PR's verified deployment.
            fields = ("release", "deploy_run", "tip", "deploy_activity")
            facts = {**facts, **{key: previous[key] for key in fields if key in previous}}
        changed = bool(facts and (_state(facts) != _state(previous) or expires and expires < now))
        expired = bool(not facts and expires and row.attempted <= expires < now)
        row.attempted = now
        if facts:
            row.checked, row.facts = now, facts
        if changed or expired:
            await _signal(db, pair, now)
        await db.commit()
